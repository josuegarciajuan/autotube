"""Orquestador distribuido: envuelve el pipeline clásico SIN modificarlo.

Hereda `PipelineOrchestrator` y solo sustituye `phase_video` por una versión que
pre-renderiza las escenas en los nodos de SuperServer y las deposita en la caché
de segmentos que el editor legacy ya sabe reutilizar
(`output/videos/segments/<video_id>/scene_NNNN.mp4`).

Garantías:
  - Si algo falla o no es seguro (asset repetido, escena sin asset, nodo caído),
    se cae al render local: `super().phase_video(...)`.
  - Todo-o-nada: no se deja un conjunto parcial de segmentos que rompería el
    dedup/offsets del editor si este tuviera que completar escenas en local.
  - El nodo nunca ve la DB ni secretos: solo manifiesto + asset.
"""
from __future__ import annotations

import logging
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
import uuid
import zlib
from pathlib import Path
from typing import Optional

from config import settings as settings_mod
from orchestrator import PipelineOrchestrator
from . import dsl_client
from .ai_image_cache import CachedLocalSDProvider
from .model import atomic_write_json, sanitize_id
from .render_plan import build_scene_plans
from .scene_plan import (
    DuplicateAssetError,
    MissingAssetError,
    ScenePlanError,
    build_manifests,
    stage_scene,
)
from .validate import validate_scene_result

logger = logging.getLogger(__name__)

SEGMENT_NAME = "scene_{:04d}.mp4"


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int = 0) -> int:
    """Entero de entorno tolerante: vacío o no numérico → ``default``."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return default


def _dist_repair_rounds() -> int:
    """Rondas de relanzamiento del exec distribuido COMPLETO antes del fallback local.

    El motor falla el exec entero si una sola unidad agota sus reintentos, así que
    en vez de tirar todo a render local se relanza el exec completo con id nuevo:
    el scheduler re-planifica entre nodos elegibles y las unidades vuelven a tener
    intentos (posiblemente en otro nodo). Opt-in con ``AUTOTUBE_DIST_REPAIR``
    (default on); ``AUTOTUBE_DIST_REPAIR_ROUNDS`` (default 2). 0 = comportamiento
    antiguo (un solo intento).
    """
    if not _env_flag("AUTOTUBE_DIST_REPAIR", True):
        return 0
    return max(0, _env_int("AUTOTUBE_DIST_REPAIR_ROUNDS", 2))


def _dist_excluded_nodes() -> list:
    """Nodos a EXCLUIR de las ejecuciones distribuidas (denylist del motor).

    Lista separada por comas en ``AUTOTUBE_DIST_EXCLUDED_NODES``. Sirve para
    apartar de los pre-render los nodos que ya están muy cargados con su propio
    trabajo local (p. ej. ``liveyourdre2``, que corre el pipeline long-form y el
    plano de control). Vacío/ausente = sin exclusión (comportamiento legacy). El
    motor valida los nombres y rechaza la petición si deja la ejecución sin nodos.
    """
    raw = os.environ.get("AUTOTUBE_DIST_EXCLUDED_NODES", "")
    return [n.strip() for n in str(raw).split(",") if n.strip()]


AI_IMAGES_CACHE = "_dist_cache"


def _dist_stall_is_fatal(*, status_seen: bool, inflight: int, pending: int,
                         elapsed: float, stall_sec: float) -> bool:
    """Decide whether a distributed execution is truly stalled.

    A unit that is ``inflight`` may simply be queued for capacity on a busy
    node; the engine already enforces per-unit timeouts and its own deadline.
    Cancelling at 900 s just because ``accepted`` did not grow truncated valid
    86-scene renders and 4-batch concats (videos #2734/#2738), forcing a local
    fallback under memory pressure.  Only cancel when the engine publishes no
    status at all, or when it has no work in flight/pending.
    """
    if elapsed <= stall_sec:
        return False
    if not status_seen:
        return True
    return inflight <= 0 and pending <= 0


# Errores que indican espera por capacidad del entorno (otro long-form activo,
# flota sin nodo disponible) y NO un timeout real de ejecución. No deben
# consumir rondas de reparación: se espera con backoff acotado y se relanza.
_CAPACITY_WAIT_ERROR_PATTERNS = (
    "otro long-form",
    "long-form(s) en curso",
    "local_fallback_deferred",
    "capacity_deferred",
    "sin nodo compatible",
    "no compatible node",
    "sin nodos",
    "no hay nodos",
    "no nodes available",
    "capacidad",
    "capacity",
    "busy",
)


def _is_capacity_wait_error(err: str | None) -> bool:
    low = str(err or "").lower()
    return any(p in low for p in _CAPACITY_WAIT_ERROR_PATTERNS)


def _summary_progress(summary) -> tuple[int, int] | None:
    """(accepted, generated) del motor si el resumen los publica."""
    try:
        p = (summary or {}).get("progress")
        if isinstance(p, dict) and ("accepted" in p or "generated" in p):
            return int(p.get("accepted") or 0), int(p.get("generated") or 0)
    except Exception:
        pass
    return None


def _dist_capacity_wait_sec() -> float:
    try:
        return max(0.0, float(
            os.environ.get("AUTOTUBE_DIST_CAPACITY_WAIT_SEC", "60") or 60
        ))
    except (TypeError, ValueError):
        return 60.0


def _dist_max_capacity_waits() -> int:
    try:
        return max(1, _env_int("AUTOTUBE_DIST_MAX_CAPACITY_WAITS", 6))
    except Exception:
        return 6


class DistributedOrchestrator(PipelineOrchestrator):
    """Pipeline clásico + render de escenas repartido en la flota."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Parches de estabilidad del LLM: opt-in (por defecto OFF en producción
        # para no alterar la generación de guion; el piloto los activa).
        if _env_flag("AUTOTUBE_DIST_LLM_PATCH", False):
            try:
                from .llm_patch import apply_llm_stability_patches
                apply_llm_stability_patches()
            except Exception as exc:  # nunca impedir la construcción
                logger.warning("[%s] No se pudieron aplicar parches LLM: %s", self.canal, exc)

    # ── Fase 4 sustituida: render distribuido con fallback local ────────────
    def phase_video(self, script: dict, audio_data: dict,
                    media_assets: list, job_id: int = None) -> Optional[dict]:
        dist_failed = None
        if _env_flag("AUTOTUBE_DIST_RENDER_V2", False):
            try:
                if self._pre_render_scenes_v2(script, audio_data, media_assets, job_id):
                    logger.info("[%s] Render v2 distribuido completo; ensamblado local.",
                                self.canal)
            except Exception as exc:  # noqa: BLE001 — all-or-nothing => local
                dist_failed = str(exc)
                logger.warning(
                    "[%s] Render v2 distribuido no aplicable (%s: %s). "
                    "Render local completo (identidad garantizada).",
                    self.canal, type(exc).__name__, exc,
                )
        elif _env_flag("AUTOTUBE_DIST_RENDER", False):
            try:
                if self._pre_render_scenes(script, audio_data, media_assets, job_id):
                    logger.info("[%s] Render distribuido completo; ensamblado local.",
                                self.canal)
            except Exception as exc:  # noqa: BLE001 — cualquier fallo => local
                logger.warning(
                    "[%s] Render distribuido no aplicable (%s: %s). "
                    "Se renderiza en local como hasta ahora.",
                    self.canal, type(exc).__name__, exc,
                )
        if dist_failed:
            # El fallback local (render completo) solo es seguro si no hay otro
            # long-form pesado en curso y hay RAM. Si no, se propaga un error
            # retryable (`local_fallback_deferred`) para reencolar el vídeo en
            # vez de lanzar un segundo render local / morir por OOM.
            self._assert_local_fallback_allowed("render", dist_failed)
        if _env_flag("AUTOTUBE_DIST_CONCAT", False):
            self._install_dist_concat()
        try:
            result = super().phase_video(script, audio_data, media_assets, job_id=job_id)
            # ── Preserve real failure cause (fix oct 2026) ────────────────
            # When local assembly returns falsy (None/empty) after a known
            # distributed failure, raise with the dist cause so the worker
            # error message contains the real reason (no compatible node,
            # timeout, etc.) instead of generic "Fallo el ensamblaje".
            if not result and dist_failed:
                raise RuntimeError(
                    f"{dist_failed} | ensamblaje local devolvio vacio"
                )
            return result
        except Exception as local_exc:  # noqa: BLE001 — escalada tras fallback local
            # Escalada reparar → local → re-encolar: si el render distribuido
            # agotó la reparación Y el render local también falló, se propaga el
            # marcador para que el worker re-encole el vídeo desde cero (tope
            # MAX_RETRY_ATTEMPTS) en vez de dejarlo muerto.
            if dist_failed and "dist_repair_exhausted" in dist_failed:
                raise RuntimeError(
                    f"{dist_failed} | fallback local también falló: {local_exc}"
                ) from local_exc
            raise

    # ── Imágenes IA: pre-generación distribuida (opt-in, all-or-nothing) ─────
    def _prefetch_ai_images(self, bloques, scene_ranges, script=None):
        """Pre-genera las imágenes IA en la flota y sirve a `local_sd` de caché.

        Sin `AUTOTUBE_DIST_IMAGES=1` es no-op (ruta local intacta). Cualquier
        fallo se registra y deja el pipeline local sin cambios.
        """
        if not _env_flag("AUTOTUBE_DIST_IMAGES", False):
            return None
        if not scene_ranges:
            return None
        if getattr(self.media_fetcher, "_local_sd", None) is None:
            logger.info("[%s] ai-image: sin proveedor local_sd; ruta local.", self.canal)
            return None
        # Acotar la pre-generación a las escenas cuyo PRIMER tier es IA. Las
        # `video_priority`/`stock_image_priority` intentan stock primero y solo
        # llegan a local_sd como fallback tardío: pre-generarlas es coste puro
        # (antes se generaba 1 imagen por CADA escena → ~2 h de flota por vídeo).
        # Reutilizamos la clasificación real del media_fetcher para no divergir.
        only_indices = None
        cap = int(os.environ.get("AUTOTUBE_DIST_SD_MAX_SCENES", "0") or 0)
        try:
            _, _, scene_types = self.media_fetcher._classify_scenes(scene_ranges)
            only_indices = {i for i, t in scene_types.items() if t == "ai_image"}
        except Exception as exc:  # noqa: BLE001 — si no se puede clasificar, no acotamos
            logger.warning(
                "[%s] ai-image: clasificación de tiers no disponible (%s); sin acotar.",
                self.canal, exc,
            )
        if only_indices is not None:
            if cap > 0 and len(only_indices) > cap:
                # Cap de seguridad (AUTOTUBE_DIST_SD_MAX_SCENES): prioriza las
                # primeras escenas AI-tier por orden de narración.
                only_indices = set(sorted(only_indices)[:cap])
            if not only_indices:
                logger.info(
                    "[%s] ai-image: ninguna escena AI-tier; la flota no pre-genera.",
                    self.canal,
                )
                try:
                    from pipeline.observability import obs_event
                    obs_event(
                        "dist_ai_prefetch_scope", channel=self.canal,
                        scene_ranges=len(scene_ranges), ai_tier=0, decision="no_ai_scenes",
                    )
                except Exception:
                    pass
                return None
        try:
            try:
                from pipeline.observability import obs_event
                obs_event(
                    "dist_ai_prefetch_scope", channel=self.canal,
                    scene_ranges=len(scene_ranges),
                    ai_tier=(len(only_indices) if only_indices is not None else None),
                    cap=cap or None, decision="prefetch",
                )
            except Exception:
                pass
            return self._prefetch_ai_images_dist(
                scene_ranges, script, only_indices=only_indices,
            )
        except Exception as exc:  # noqa: BLE001 — cualquier fallo => local
            logger.warning(
                "[%s] Pre-generación IA distribuida no aplicable (%s: %s); local.",
                self.canal, type(exc).__name__, exc,
            )
            try:
                from pipeline.observability import obs_event
                obs_event(
                    "dist_ai_prefetch_fallback_local", channel=self.canal,
                    error_type=type(exc).__name__, error=str(exc)[:200],
                )
            except Exception:
                pass
            return None

    def _prefetch_ai_images_dist(self, scene_ranges: list, script: Optional[dict],
                                 only_indices: Optional[set[int]] = None):
        mf = self.media_fetcher
        provider = mf._local_sd
        n_scenes = len(scene_ranges)  # total real (para prompts/semillas 1:1)
        # Escenas a pre-generar: por defecto todas; con `only_indices`, solo las
        # AI-tier. Se preserva el índice GLOBAL para que `_build_ai_request` y el
        # hash de prompt coincidan exactamente con `_try_ai_image_chain`.
        selected = [(i, s) for i, s in enumerate(scene_ranges)
                    if only_indices is None or i in only_indices]
        n_expected = len(selected)
        if n_expected == 0:
            return None
        video_id = int(self.db_video_id or 0)
        script_id = str((script or {}).get("id") or "")
        seed_salt = f"{self.canal}:{video_id}:{script_id}"

        # Parámetros congelados del proveedor local (mismos que usaría la casa).
        steps = int(getattr(provider, "num_inference_steps", 8) or 8)
        width = int(getattr(provider, "width", 768) or 768)
        height = int(getattr(provider, "height", 432) or 432)
        model_id = str(getattr(provider, "model_id", "") or "")
        upscale_min = getattr(provider, "upscale_min", None)
        upscale_model = getattr(provider, "upscale_model", None)
        upscale_sharpen = bool(getattr(provider, "upscale_sharpen", True))
        upscale_amount = float(getattr(provider, "upscale_sharpen_amount", 0.4))
        upscale_sigma = float(getattr(provider, "upscale_sharpen_sigma", 2.0))

        # Staging ABSOLUTO: el engine hace `existsSync` desde su cwd.
        cache_root = (Path(settings_mod.OUTPUT_DIR) / "ai_images" /
                      AI_IMAGES_CACHE / str(video_id or "adhoc")).resolve()
        cache_root.mkdir(parents=True, exist_ok=True)
        staging = (cache_root / "_staging").resolve()
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True, exist_ok=True)

        images_params = []
        prompt_by_key: dict[str, str] = {}
        for i, scene in selected:
            prompt, negative, _seed = mf._build_ai_request(scene, i, n_scenes)
            digest8 = hashlib.sha1(
                f"{seed_salt}:{i}:{prompt}".encode("utf-8")
            ).hexdigest()[:8]
            seed = int(digest8, 16) % (2 ** 31)
            key = f"{i:04d}"
            d = staging / f"scene_{i:04d}"
            d.mkdir(parents=True, exist_ok=True)
            request = {
                "key": key,
                "index": i,
                "prompt": prompt,
                "negative_prompt": negative,
                "seed": seed,
                "width": width,
                "height": height,
                "steps": steps,
                "output": f"scene_{i:04d}.jpg",
                "model_id": model_id or None,
                "upscale_min": list(upscale_min) if upscale_min else None,
                "upscale_model": upscale_model,
                "upscale_sharpen": upscale_sharpen,
                "upscale_sharpen_amount": upscale_amount,
                "upscale_sharpen_sigma": upscale_sigma,
            }
            atomic_write_json(str(d / "request.json"), request)
            images_params.append({"key": key, "dir": d.name, "request": "request.json"})
            prompt_by_key[key] = prompt

        nonce = os.environ.get("AUTOTUBE_DIST_EXEC_NONCE", "").strip()
        base = f"atube-img-{self.canal}-{video_id or 'x'}"
        exec_id = sanitize_id(
            f"{base}-{nonce}" if nonce else f"{base}-{uuid.uuid4().hex[:8]}"
        )
        tags = [t.strip() for t in
                os.environ.get("AUTOTUBE_SD_TAGS", "local-sd").split(",") if t.strip()]
        params = {
            "stagingDir": str(staging),
            "images": images_params,
            "image": os.environ.get("AUTOTUBE_SD_IMAGE", "autotube-sd:1"),
            "worker": "pipeline_dist/image_worker.py",
            "codeDir": os.environ.get("AUTOTUBE_RUNTIME_DIR", "/opt/taildeck/autotube"),
            "modelDir": os.environ.get(
                "AUTOTUBE_SD_MODELS", "/opt/taildeck/autotube/.hfcache"
            ),
            "threads": int(os.environ.get("AUTOTUBE_DIST_SD_THREADS", "3") or 3),
            "memMb": int(os.environ.get("AUTOTUBE_DIST_SD_MEM_MB", "4600") or 4600),
            "requiresTags": tags,
        }
        # La espera debe cubrir TODAS las imágenes (se reparten de forma
        # concurrente). Ceiling generoso; `wait` retorna al acabar. Se puede
        # fijar explícitamente con AUTOTUBE_DIST_SD_TIMEOUT_SEC.
        _per_img = float(os.environ.get("AUTOTUBE_DIST_SD_PER_IMAGE_SEC", "600") or 600)
        _ceiling = float(os.environ.get("AUTOTUBE_DIST_SD_TIMEOUT_SEC", "0") or 0)
        if _ceiling <= 0:
            _ceiling = max(1800.0, n_expected * _per_img)
        timeout = _ceiling

        # Cota dura del MOTOR (deadlineSec): evita que una unidad nunca
        # planificada (nodo no elegible, engine caído) bloquee la ejecución.
        # Coherente con maxAttempts=3 → presupuesto base × 3 + 300 s de margen.
        _deadline_env = _env_int("AUTOTUBE_DIST_DEADLINE_SEC", 0)
        if _deadline_env > 0:
            _deadline = _deadline_env
        else:
            _deadline = int(max(1800.0, n_expected * _per_img) * 3 + 300)

        self._emit_progress(43, "images", f"Imágenes IA en la flota: 0/{n_expected}")
        eid = dsl_client.submit(
            "autotube-ai-image", params, exec_id=exec_id,
            label=f"autotube ai-image {self.canal}",
            max_inflight=int(os.environ.get("AUTOTUBE_DIST_SD_MAX_INFLIGHT", "6") or 6),
            max_attempts=3, max_units=len(images_params) + 16,
            deadline_sec=_deadline,
            excluded_nodes=_dist_excluded_nodes(),
            req={"cores": params["threads"], "memMb": params["memMb"]},
        )
        logger.info("[%s] ai-image exec=%s (%d escenas AI-tier de %d)",
                    self.canal, eid, n_expected, n_scenes)

        def _progress(summary: dict) -> None:
            p = (summary or {}).get("progress") or {}
            acc = int(p.get("accepted") or 0)
            self._emit_progress(
                43 + int(8 * acc / max(1, n_expected)), "images",
                f"Imágenes IA en la flota: {acc}/{n_expected}",
            )

        summary = self._wait_dist_stall_aware(
            eid, timeout, _progress,
            stall_sec=float(os.environ.get("AUTOTUBE_DIST_SD_STALL_SEC", "900") or 900),
        )
        try:
            from pipeline.observability import obs_event
            _p = (summary or {}).get("progress") or {}
            obs_event(
                "dist_ai_prefetch_result", channel=self.canal, exec_id=eid,
                requested=n_expected, status=summary.get("status"),
                accepted=int(_p.get("accepted") or 0),
                generated=int(_p.get("generated") or 0),
            )
        except Exception:
            pass
        if summary.get("status") != "done":
            raise ScenePlanError(
                f"ai-image {summary.get('status')}: {summary.get('error')}"
            )
        # Resiliencia: una imagen concreta inválida/vacía NO debe tumbar toda la
        # pre-generación (all-or-nothing). Antes un solo `ScenePlanError: imagen
        # 0078 inválida o vacía` abortaba el lote entero → TODAS las escenas IA
        # caían a SD local (~320 s/imagen) y el vídeo tardaba horas (timeouts y
        # falsos "generation_stalled", p. ej. #2651/#2652). Ahora se saltan las
        # entradas inválidas y solo esas escenas resuelven en local; el resto usa
        # la caché de la flota.
        entries = (summary.get("result") or {}).get("images") or []
        if len(entries) != n_expected:
            logger.warning(
                "[%s] ai-image devolvió %d/%d imágenes — se cachean las válidas",
                self.canal, len(entries), n_expected,
            )

        cache_by_hash: dict[str, str] = {}
        skipped = 0
        for entry in entries:
            key = str(entry.get("key"))
            out_dir, fn = entry.get("outDir"), entry.get("filename")
            if not out_dir or not fn:
                logger.warning("[%s] ai-image imagen %s sin outDir/filename — saltada", self.canal, key)
                skipped += 1
                continue
            src = os.path.join(str(out_dir), str(fn))
            if not os.path.exists(src) or os.path.getsize(src) < 1024:
                logger.warning(
                    "[%s] ai-image imagen %s inválida/vacía — saltada (esa escena resolverá en local)",
                    self.canal, key,
                )
                skipped += 1
                continue
            digest = hashlib.md5(
                (prompt_by_key.get(key) or "").encode("utf-8")
            ).hexdigest()[:10]
            dst = cache_root / f"dist_{video_id or 'x'}_{key}.jpg"
            shutil.copy2(src, dst)
            cache_by_hash[digest] = str(dst)

        if not cache_by_hash:
            # Ninguna imagen válida: la flota no sirvió → caer a local (comportamiento previo).
            raise ScenePlanError(
                f"ai-image: 0/{len(entries)} imágenes válidas (saltadas {skipped})"
            )
        if skipped:
            logger.warning(
                "[%s] ai-image: %d imagen(es) saltada(s); %d en caché (las saltadas resolverán en local)",
                self.canal, skipped, len(cache_by_hash),
            )

        # Instala la caché: `_try_ai_image_chain` la consulta por hash de prompt.
        mf._local_sd = CachedLocalSDProvider(mf._local_sd, cache_by_hash)
        logger.info("[%s] ai-image OK: %d imágenes en caché (%s)",
                    self.canal, len(cache_by_hash), cache_root)
        try:
            from pipeline.observability import obs_event
            obs_event(
                "dist_ai_prefetch_cached", channel=self.canal,
                images=len(cache_by_hash), requested=n_expected,
            )
        except Exception:
            pass
        return cache_by_hash

    def _wait_dist_stall_aware(self, eid: str, timeout: float,
                               progress_cb=None, stall_sec: float = 900.0,
                               phase: str = "images") -> dict:
        """Espera una ejecución distribuida con guardia de estancamiento.

        El latido de progreso es la **salida real** (``accepted`` o ``generated``
        creciendo), no el mero hecho de que haya unidades ``inflight``: un worker
        colgado deja ``inflight>0`` indefinidamente y antes se interpretaba como
        "vivo", lo que podía colgar el vídeo hasta el timeout completo. Si no se
        acepta ninguna unidad nueva durante ``stall_sec``, se cancela y se lanza
        para caer a la ruta local.

        Genérico para cualquier fase distribuida (``phase``): solo depende de
        ``dsl_client`` y del reloj, no de atributos de la fase de imágenes.
        """
        deadline = time.time() + float(timeout)
        last_progress = time.time()
        last_accepted = -1
        last_generated = -1
        last = None
        while time.time() < deadline:
            st = dsl_client.status(eid)
            accepted = last_accepted
            generated = last_generated
            inflight = 0
            pending = 0
            if st is not None:
                if progress_cb is not None:
                    try:
                        progress_cb(st)
                    except Exception:  # noqa: BLE001 — el progreso nunca rompe
                        pass
                last = st
                if st.get("status") in dsl_client.TERMINAL:
                    return st
                p = st.get("progress") or {}
                inflight = int(p.get("inflight") or 0)
                accepted = int(p.get("accepted") or 0)
                generated = int(p.get("generated") or 0)
                pending = int(p.get("pending") or 0)
                if accepted > last_accepted or generated > last_generated:
                    last_progress = time.time()
                    last_accepted = accepted
                    last_generated = generated
            # Guardia de estancamiento. No cancela mientras el motor tenga
            # unidades inflight/pending: pueden estar esperando capacidad y el
            # motor ya gobierna su timeout/deadline. Antes se cancelaba a los
            # 900 s aunque 81/86 escenas ya estuvieran aceptadas, forzando el
            # fallback local y el OOM posterior.
            _elapsed = time.time() - last_progress
            if _dist_stall_is_fatal(
                status_seen=(st is not None), inflight=inflight,
                pending=pending, elapsed=_elapsed, stall_sec=stall_sec,
            ):
                dsl_client.cancel(eid)
                try:
                    from pipeline.observability import obs_event
                    obs_event(
                        "dist_ai_prefetch_stall", phase=phase,
                        exec_id=eid, stall_sec=stall_sec,
                        accepted=accepted, generated=generated,
                        inflight=inflight, pending=pending,
                    )
                except Exception:
                    pass
                raise ScenePlanError(
                    f"sin progreso {stall_sec:.0f}s "
                    f"(accepted={accepted}, generated={generated}, "
                    f"inflight={inflight}, pending={pending}); cancelado"
                )
            time.sleep(2.0)
        dsl_client.cancel(eid)
        raise ScenePlanError(f"{phase} timeout {timeout:.0f}s; cancelado")

    def _assert_local_fallback_allowed(self, phase: str, reason: str) -> None:
        """Guard the local fallback against memory over-commit.

        When the fleet fails after its repair rounds, falling back to a local
        render while another long-form is in media/render is what turned a
        distributed hiccup into an OOM (#2734/#2738).  Requeue instead of
        forcing a second heavy local phase; the queue consumer will run it when
        resources are free.
        """
        try:
            from pipeline.ram_governor import available_mb
            from config.settings import MIN_FREE_FOR_RENDER_MB

            avail = available_mb()
            if avail >= 0 and avail < int(MIN_FREE_FOR_RENDER_MB):
                raise ScenePlanError(
                    f"local_fallback_deferred: {phase}: solo {avail} MB libres "
                    f"(< {MIN_FREE_FOR_RENDER_MB} MB); {reason[:180]}"
                )
            others = 0
            try:
                if getattr(self, "db", None) is not None:
                    others = max(0, int(self.db.count_running_longform_jobs()) - 1)
            except Exception:
                others = 0
            if others > 0:
                raise ScenePlanError(
                    f"local_fallback_deferred: {phase}: {others} long-form(s) "
                    f"en curso; no se lanza otro render local ({reason[:180]})"
                )
            logger.warning(
                "[%s] Fallback local autorizado (%s) — RAM=%s MB, sin otros "
                "long-forms activos", self.canal, phase, avail,
            )
        except ScenePlanError:
            raise
        except Exception as exc:  # noqa: BLE001 — fail-open ante fallo del gate
            logger.debug("[%s] local fallback gate skipped: %s", self.canal, exc)

    # ── Render v2: mismo código, estado congelado, todo-o-nada ──────────────
    @staticmethod
    def _json_safe_config(config) -> Optional[dict]:
        try:
            raw = dict(vars(config)) if hasattr(config, "__dict__") else dict(config)
        except Exception:  # noqa: BLE001
            return None
        out = {}
        for k, v in raw.items():
            if k.startswith("_") or callable(v):
                continue
            try:
                json.dumps(v)
                out[k] = v
            except TypeError:
                if isinstance(v, (tuple, set)):
                    out[k] = list(v)
        return out

    @staticmethod
    def _json_safe(obj):
        """Convierte recursivamente a tipos JSON-serializables (Path→str, etc.)."""
        if isinstance(obj, dict):
            return {str(k): DistributedOrchestrator._json_safe(v) for k, v in obj.items()}
        if isinstance(obj, (list, tuple, set)):
            return [DistributedOrchestrator._json_safe(v) for v in obj]
        if isinstance(obj, Path):
            return str(obj)
        if isinstance(obj, (str, int, float, bool)) or obj is None:
            return obj
        return str(obj)

    @staticmethod
    def _dist_with_repair(*, submit_fn, wait_fn, is_complete, phase: str,
                          canal: str, repair_rounds: int, obs_name: str,
                          attempt_ctx: Optional[dict] = None,
                          capacity_wait_sec: Optional[float] = None,
                          max_capacity_waits: Optional[int] = None,
                          sleep_fn=None) -> dict:
        """``submit → wait`` con relanzamiento del exec COMPLETO antes de rendirse.

        El motor (``distengine.js::_maybeCombine``) falla el exec entero en cuanto
        una sola unidad agota sus reintentos y no publica unidades parciales, así
        que no se puede "rellenar solo lo que falta" desde aquí. En su lugar, ante
        un exec incompleto o un estancamiento, se reenvía el exec COMPLETO con un
        **id nuevo**: el scheduler lo re-planifica entre los nodos elegibles y las
        unidades vuelven a tener intentos, normalmente en otro nodo.

        Diferencias (dic 2026):
          * Un fallo por **espera de capacidad** (otro long-form activo, flota sin
            nodo compatible) NO es un timeout real: se espera con backoff acotado
            y se relanza sin consumir rondas de reparación.
          * Si un relanzamiento no aporta **ningún progreso medible** (misma
            ``accepted``/``generated`` que la ronda anterior), no se queman más
            rondas: se corta con ``dist_repair_exhausted``.
          * Si se agotan las rondas por un fallo real, se conserva el marcador
            ``dist_repair_exhausted`` para el fallback local/re-encolado.

        ``submit_fn(attempt) -> eid``, ``wait_fn(eid) -> summary``,
        ``is_complete(summary) -> bool``. Lanza ``ScenePlanError`` si se agotan
        las ``repair_rounds`` (el llamante cae entonces a la ruta local). Con
        ``repair_rounds=0`` el comportamiento es el antiguo (un solo intento)
        salvo las esperas de capacidad.
        """
        attempt = 0
        capacity_waits = 0
        last_err = ""
        last_progress: Optional[tuple[int, int]] = None
        stale_progress_rounds = 0
        cap_wait_sec = (
            _dist_capacity_wait_sec() if capacity_wait_sec is None
            else max(0.0, float(capacity_wait_sec))
        )
        cap_wait_max = (
            _dist_max_capacity_waits() if max_capacity_waits is None
            else max(1, int(max_capacity_waits))
        )
        _sleep = sleep_fn or time.sleep

        def _exhausted(err: str, extra: str = "") -> ScenePlanError:
            err = err or f"{phase} incompleto"
            suffix = f" ({extra})" if extra else ""
            # Marcador reconocible por el re-encolado del worker
            # (`_auto_retry_if_transient`): el subproceso distribuido delegado
            # falló tras agotar las rondas de reparación → el llamante caerá a
            # local y, si éste también falla, el vídeo se reintenta desde cero.
            logger.warning(
                "[%s] %s: reparación distribuida agotada%s (%s) — "
                "dist_repair_exhausted; fallback local y, si falla, re-encolado.",
                canal, phase, suffix, err[:200],
            )
            return ScenePlanError(f"dist_repair_exhausted: {err}{suffix}")

        while True:
            eid = submit_fn(attempt)
            progress_after = None
            try:
                summary = wait_fn(eid)
                progress_after = _summary_progress(summary)
                if is_complete(summary):
                    return summary
                last_err = f"{phase} {summary.get('status')}: {summary.get('error')}"
            except ScenePlanError as exc:
                summary = None
                last_err = str(exc)

            # ── Espera de capacidad (otro long-form / sin nodo) vs timeout real ──
            if _is_capacity_wait_error(last_err):
                if capacity_waits >= cap_wait_max:
                    raise _exhausted(
                        last_err,
                        f"espera de capacidad agotada tras {capacity_waits} esperas",
                    )
                capacity_waits += 1
                wait_s = cap_wait_sec * (2 ** (capacity_waits - 1))
                logger.warning(
                    "[%s] %s espera de capacidad (no es timeout real): %s — "
                    "esperando %.0fs y reintentando sin consumir ronda (%d/%d).",
                    canal, phase, last_err[:160], wait_s, capacity_waits, cap_wait_max,
                )
                try:
                    from pipeline.observability import obs_event
                    obs_event(obs_name, channel=canal, exec_id=eid,
                              attempt=attempt, capacity_wait=capacity_waits,
                              reason=last_err[:200], **(attempt_ctx or {}))
                except Exception:
                    pass
                if wait_s > 0:
                    _sleep(wait_s)
                continue

            # ── Corte temprano: relanzar sin progreso medible no repara nada ──
            if progress_after is not None:
                if last_progress is not None and progress_after <= last_progress:
                    stale_progress_rounds += 1
                else:
                    stale_progress_rounds = 0
                if last_progress is None or progress_after > last_progress:
                    last_progress = progress_after
                if stale_progress_rounds >= 1 and attempt >= 1:
                    raise _exhausted(
                        last_err,
                        f"sin progreso medible tras relanzar (progress={progress_after})",
                    )

            if attempt >= repair_rounds:
                raise _exhausted(last_err)

            attempt += 1
            logger.warning(
                "[%s] %s ronda %d incompleta (%s) — relanzando EXEC COMPLETO en la "
                "flota (el scheduler reasigna en otro nodo) antes del fallback local.",
                canal, phase, attempt, last_err[:160],
            )
            try:
                from pipeline.observability import obs_event
                obs_event(obs_name, channel=canal, exec_id=eid, attempt=attempt,
                          reason=last_err[:200], **(attempt_ctx or {}))
            except Exception:
                pass

    def _pre_render_scenes_v2(self, script, audio_data, media_assets, job_id) -> bool:
        scene_ranges = getattr(self, "_last_scene_ranges", None)
        if not scene_ranges or not media_assets or len(scene_ranges) != len(media_assets):
            raise ScenePlanError("scene_ranges/media_assets no alineados")
        ve = self.video_editor
        seed_base = int(self.db_video_id or job_id or 0)
        ve._video_seed = seed_base
        plans = build_scene_plans(ve, scene_ranges, media_assets)
        if not all(p.get("reproducible") for p in plans):
            raise ScenePlanError("alguna escena no reproducible → render local completo")

        seg_dir = (Path(settings_mod.VIDEOS_DIR) / "segments" /
                   str(self.db_video_id or job_id or "adhoc")).resolve()
        seg_dir.mkdir(parents=True, exist_ok=True)
        staging = seg_dir / "_dist_staging_v2"
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True, exist_ok=True)

        cfg_json = self._json_safe_config(self.config)
        scenes_params = []
        for i, (br, asset, plan) in enumerate(zip(scene_ranges, media_assets, plans)):
            ap = str(asset.get("path") or "")
            if not ap or not Path(ap).exists():
                raise ScenePlanError(f"asset inexistente en escena {i}")
            d = staging / f"scene_{i:04d}"
            d.mkdir(parents=True, exist_ok=True)
            base = Path(ap).name
            try:
                os.link(ap, d / base)
            except OSError:
                shutil.copy2(ap, d / base)
            manifest = {
                "config": cfg_json, "seed_base": seed_base, "index": i,
                "block_range": self._json_safe(br),
                "asset": self._json_safe(asset),
                "plan": self._json_safe(plan),
            }
            atomic_write_json(str(d / "manifest.json"), manifest)
            scenes_params.append({"key": f"{i:04d}", "dir": d.name,
                                  "manifest": "manifest.json", "index": i})

        nonce = os.environ.get("AUTOTUBE_DIST_EXEC_NONCE", "").strip()
        base_id = f"atube-render2-{self.canal}-{self.db_video_id or 'x'}"
        tags = [t.strip() for t in
                os.environ.get("AUTOTUBE_RENDER_TAGS", "render").split(",") if t.strip()]
        params = {
            "stagingDir": str(staging),
            "scenes": scenes_params,
            "image": os.environ.get("AUTOTUBE_WORKER_IMAGE", "autotube-worker:1"),
            "worker": "pipeline_dist/render_worker.py",
            "threads": int(os.environ.get("AUTOTUBE_DIST_THREADS", "2") or 2),
            "memMb": int(os.environ.get("AUTOTUBE_DIST_MEM_MB", "2048") or 2048),
            "requiresTags": tags,
        }
        _render_base = float(os.environ.get("AUTOTUBE_DIST_TIMEOUT_SEC", "1800") or 1800) + 120
        # Timeout adaptativo: 211 escenas a 2 hilos no caben en 32 min. Dar
        # margen por escena evita cancelar una flota que iba a terminar, sin
        # convertirlo en un timeout infinito.
        _render_adaptive = 600.0 + 12.0 * len(scenes_params)
        _render_timeout = min(3600.0, max(_render_base, _render_adaptive))
        # Cota dura del MOTOR (deadlineSec): evita que una unidad nunca
        # planificada bloquee la ejecución. maxAttempts=3 → ×3 + margen.
        _render_deadline_env = _env_int("AUTOTUBE_DIST_RENDER_DEADLINE_SEC", 0)
        if _render_deadline_env > 0:
            _render_deadline = _render_deadline_env
        else:
            _render_deadline = int(_render_timeout * 3 + 300)
        self._emit_progress(38, "video", f"Render v2 distribuido: {len(scenes_params)} escenas")

        def _progress(summary: dict) -> None:
            p = (summary or {}).get("progress") or {}
            acc = int(p.get("accepted") or 0)
            tot = len(scenes_params)
            self._emit_progress(
                38 + int(23 * acc / max(1, tot)), "video",
                f"Render v2 distribuido: {acc}/{tot} escenas",
            )

        repair_rounds = _dist_repair_rounds()
        _submit_seq = 0

        def _submit(attempt_index: int) -> str:
            nonlocal _submit_seq
            _submit_seq += 1
            exec_id = sanitize_id(
                f"{base_id}-{nonce}-r{attempt_index}-s{_submit_seq}" if nonce
                else f"{base_id}-{uuid.uuid4().hex[:8]}"
            )
            eid = dsl_client.submit(
                "autotube-render-scene", params, exec_id=exec_id,
                label=f"autotube render v2 {self.canal}",
                max_inflight=int(os.environ.get("AUTOTUBE_DIST_MAX_INFLIGHT", "0") or 0) or None,
                max_attempts=3, max_units=len(scenes_params) + 16,
                deadline_sec=_render_deadline,
                excluded_nodes=_dist_excluded_nodes(),
                req={"cores": 2, "memMb": 2048},
            )
            logger.info("[%s] Render v2 exec=%s (%d escenas, ronda %d/%d)",
                        self.canal, eid, len(scenes_params), attempt_index, repair_rounds)
            return eid

        def _wait(eid: str) -> dict:
            return self._wait_dist_stall_aware(
                eid, _render_timeout, _progress,
                stall_sec=float(os.environ.get("AUTOTUBE_DIST_RENDER_STALL_SEC", "900") or 900),
                phase="render v2",
            )

        def _complete(summary: dict) -> bool:
            return (summary.get("status") == "done"
                    and len(dsl_client.accepted_scenes(summary)) == len(scenes_params))

        summary = self._dist_with_repair(
            submit_fn=_submit, wait_fn=_wait, is_complete=_complete,
            phase="render v2", canal=self.canal, repair_rounds=repair_rounds,
            obs_name="dist_render_repair",
            attempt_ctx={"scenes": len(scenes_params)},
        )

        scenes = dsl_client.accepted_scenes(summary)
        placed = []
        try:
            for entry in scenes:
                key = str(entry.get("key"))
                out_dir, fn = entry.get("outDir"), entry.get("filename") or "scene.mp4"
                if not out_dir:
                    raise ScenePlanError(f"escena {key} sin outDir")
                src = os.path.join(str(out_dir), str(fn))
                if not os.path.exists(src) or os.path.getsize(src) < 1024:
                    raise ScenePlanError(f"escena {key} inválida o vacía")
                dest = seg_dir / f"scene_{int(key):04d}.mp4"
                tmp = dest.with_suffix(".mp4.part")
                shutil.copy2(src, tmp)
                os.replace(tmp, dest)
                placed.append(dest)
        except Exception:
            for p in placed:
                p.unlink(missing_ok=True)
            raise
        logger.info("[%s] Render v2 OK: %d segmentos en %s",
                    self.canal, len(placed), seg_dir)
        return True

    # ── Concat de batches distribuido con fallback local ────────────────────
    def _install_dist_concat(self) -> None:
        """Envuelve ``video_editor._concat_body_batched`` para repartir batches.

        La salida local se mantiene idéntica: el nodo ejecuta EXACTAMENTE el
        mismo comando ffmpeg (mismo filter_complex/encoding) en el contenedor
        hermético; ante cualquier fallo, cae al método local original.
        """
        ve = self.video_editor
        if getattr(ve, "_dist_concat_installed", False):
            return
        orig = ve._concat_body_batched

        def _wrapped(segment_paths, block_ranges, output_path, batch_size=25):
            # Batch más pequeño = push más corto por SSH. El timeout de subida
            # del executor es fijo (10 min) y un batch de 25 segmentos podía
            # superarlo en redes lentas, agotando las rondas de reparación.
            try:
                _env_bs = int(os.environ.get("AUTOTUBE_DIST_CONCAT_BATCH_SIZE", "15") or 15)
                if _env_bs > 0:
                    batch_size = max(1, min(25, _env_bs))
            except (TypeError, ValueError):
                batch_size = 15
            dist_exc = None
            try:
                if self._dist_concat_body_batched(
                    segment_paths, block_ranges, output_path, batch_size,
                ):
                    return output_path
            except Exception as exc:  # noqa: BLE001 — fallback local
                dist_exc = exc
                logger.warning(
                    "[%s] Concat distribuido no aplicable (%s: %s); local.",
                    self.canal, type(exc).__name__, exc,
                )
            if dist_exc is not None and "dist_repair_exhausted" in str(dist_exc):
                # No ejecutar el concat local si otro long-form está activo o
                # falta RAM: se reencola en vez de provocar un OOM.
                self._assert_local_fallback_allowed("concat", str(dist_exc))
            try:
                return orig(segment_paths, block_ranges, output_path, batch_size)
            except Exception as local_exc:  # noqa: BLE001 — escalada
                # Igual que en render: si el concat distribuido agotó la
                # reparación y el local también falla, se propaga el marcador
                # para re-encolar el vídeo desde cero (bounded).
                if dist_exc is not None and "dist_repair_exhausted" in str(dist_exc):
                    raise RuntimeError(
                        f"{dist_exc} | fallback local concat también falló: {local_exc}"
                    ) from local_exc
                raise

        ve._concat_body_batched = _wrapped
        ve._dist_concat_installed = True

    # ── Implementación ──────────────────────────────────────────────────────
    def _dist_concat_body_batched(self, segment_paths, block_ranges,
                                  output_path, batch_size=25) -> bool:
        """Reparte el concat por batches a la flota. True si lo hizo todo."""
        n = len(segment_paths)
        if n <= batch_size:
            return False  # listas pequeñas: local (no merece repartir)
        ve = self.video_editor
        canal = ve.canal
        film = float(canal.get("FILM_GRAIN_OPACITY", 0) or 0)
        vig = float(canal.get("VIGNETTE_INTENSITY", 0) or 0)
        preset = str(canal.get("FFMPEG_PRESET", settings_mod.FFMPEG_PRESET_DEFAULT))

        # staging efímero: TemporaryDirectory garantiza el borrado al salir del
        # ámbito (éxito o excepción). Sin esto, cada concat distribuido dejaba
        # ~1-2 GB en /tmp/autotube_concat_dist_* (fuga de disco; ver GC).
        _staging_ctx = tempfile.TemporaryDirectory(prefix="autotube_concat_dist_")
        staging = Path(_staging_ctx.name)
        batches = []
        for bi, start in enumerate(range(0, n, batch_size)):
            segs = segment_paths[start:start + batch_size]
            bdir = staging / f"batch_{start:04d}"
            bdir.mkdir(parents=True, exist_ok=True)
            names = []
            for j, sp in enumerate(segs):
                name = f"seg_{j:04d}{Path(sp).suffix or '.mp4'}"
                dst = bdir / name
                try:
                    os.link(sp, dst)
                except OSError:
                    shutil.copy2(sp, dst)
                names.append(name)
            _batch_ranges = block_ranges[start:start + batch_size]
            _planned = None
            if _batch_ranges and len(_batch_ranges) == len(names):
                def _dur(br) -> float:
                    if isinstance(br, dict):
                        return float(br.get("duration", 0) or 0)
                    try:  # (start, end) legacy tuples in tests/older callers
                        return float(br[1]) - float(br[0])
                    except (TypeError, ValueError, IndexError):
                        return 0.0

                _planned = [_dur(br) for br in _batch_ranges]
            filt, label = ve._build_duration_preserving_concat_filter(
                len(names), film_grain_opacity=film, vignette_intensity=vig,
                planned_durations=_planned,
                fps=float(getattr(ve, "fps", 24) or 24),
            )
            spec = {
                "inputs": names, "filter_complex": filt, "map_label": label,
                "codec": settings_mod.VIDEO_CODEC, "preset": preset,
                "bitrate": settings_mod.VIDEO_BITRATE, "pix_fmt": "yuv420p",
                "threads": int(getattr(settings_mod, "FFMPEG_THREADS", 4) or 4),
                "output": f"batch_{start:04d}.mp4",
                "timeout": max(900, len(names) * 15),
            }
            atomic_write_json(str(bdir / "spec.json"), spec)
            batches.append({"key": f"b{bi:04d}", "dir": bdir.name,
                            "output": spec["output"]})

        nonce = os.environ.get("AUTOTUBE_DIST_EXEC_NONCE", "").strip()
        base = f"atube-concat-{self.canal}-{self.db_video_id or 'x'}"
        tags = [t.strip() for t in
                os.environ.get("AUTOTUBE_ASSEMBLE_TAGS", "render").split(",")
                if t.strip()]
        params = {
            "stagingDir": str(staging),
            "batches": batches,
            "image": os.environ.get("AUTOTUBE_WORKER_IMAGE", "autotube-worker:1"),
            "worker": "pipeline_dist/concat_worker.py",
            "requiresTags": tags,
            "memMb": int(os.environ.get("AUTOTUBE_DIST_MEM_MB", "2048") or 2048),
        }
        _concat_timeout = float(os.environ.get("AUTOTUBE_DIST_TIMEOUT_SEC", "1800") or 1800) + 120
        # Cota dura del MOTOR (deadlineSec): evita que un batch nunca planificado
        # bloquee la ejecución. maxAttempts=2 → base × 2 + margen.
        _concat_deadline_env = _env_int("AUTOTUBE_DIST_CONCAT_DEADLINE_SEC", 0)
        if _concat_deadline_env > 0:
            _concat_deadline = _concat_deadline_env
        else:
            _concat_deadline = int(
                float(os.environ.get("AUTOTUBE_DIST_TIMEOUT_SEC", "1800") or 1800) * 2 + 300
            )
        self._emit_progress(70, "video", f"Concat distribuido: {len(batches)} batches")

        def _progress(summary: dict) -> None:
            p = (summary or {}).get("progress") or {}
            acc = int(p.get("accepted") or 0)
            tot = len(batches)
            self._emit_progress(
                70 + int(15 * acc / max(1, tot)), "video",
                f"Concat distribuido: {acc}/{tot} batches",
            )

        repair_rounds = _dist_repair_rounds()
        _submit_seq = 0

        def _submit(attempt_index: int) -> str:
            nonlocal _submit_seq
            _submit_seq += 1
            exec_id = sanitize_id(
                f"{base}-{nonce}-r{attempt_index}-s{_submit_seq}" if nonce
                else f"{base}-{uuid.uuid4().hex[:8]}"
            )
            eid = dsl_client.submit(
                "autotube-concat-batch", params, exec_id=exec_id,
                label=f"autotube concat {self.canal}",
                max_inflight=min(4, len(batches)), max_attempts=2,
                max_units=len(batches) + 8, deadline_sec=_concat_deadline,
                excluded_nodes=_dist_excluded_nodes(),
                req={
                    "cores": int(os.environ.get("AUTOTUBE_DIST_CONCAT_CORES", "2") or 2),
                    "memMb": int(os.environ.get("AUTOTUBE_DIST_MEM_MB", "2048") or 2048),
                },
            )
            logger.info("[%s] Concat distribuido exec=%s (%d batches, ronda %d/%d)",
                        self.canal, eid, len(batches), attempt_index, repair_rounds)
            return eid

        def _wait(eid: str) -> dict:
            return self._wait_dist_stall_aware(
                eid, _concat_timeout, _progress,
                stall_sec=float(os.environ.get("AUTOTUBE_DIST_CONCAT_STALL_SEC", "900") or 900),
                phase="concat",
            )

        def _complete(summary: dict) -> bool:
            its = (summary.get("result") or {}).get("batches") or []
            return summary.get("status") == "done" and len(its) == len(batches)

        summary = self._dist_with_repair(
            submit_fn=_submit, wait_fn=_wait, is_complete=_complete,
            phase="concat", canal=self.canal, repair_rounds=repair_rounds,
            obs_name="dist_concat_repair", attempt_ctx={"batches": len(batches)},
        )

        items = (summary.get("result") or {}).get("batches") or []
        merged = staging / "merged"
        merged.mkdir(parents=True, exist_ok=True)
        order = []
        for it in items:
            out_dir, fn = it.get("outDir"), it.get("filename")
            if not out_dir or not fn:
                raise ScenePlanError("batch sin outDir/filename")
            dst = merged / str(fn)
            shutil.copy2(os.path.join(str(out_dir), str(fn)), dst)
            order.append(dst)

        # Unión final LOCAL con demuxer (-c copy): idéntica a la local.
        concat_list = staging / "concat_list.txt"
        with open(concat_list, "w", encoding="utf-8") as fh:
            for p in order:
                fh.write(f"file '{os.path.abspath(p)}'\n")
        r = subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0",
             "-i", str(concat_list), "-c", "copy", "-movflags", "+faststart",
             str(output_path)],
            capture_output=True, text=True, timeout=300,
        )
        if r.returncode != 0:
            raise ScenePlanError(
                f"unión de batches falló (rc={r.returncode}): {(r.stderr or '')[-300:]}"
            )
        logger.info("[%s] Concat distribuido OK: %d batches → %s",
                    self.canal, len(batches), output_path)
        _staging_ctx.cleanup()
        return True

    def _pre_render_scenes(self, script: dict, audio_data: dict,
                           media_assets: list, job_id: Optional[int]) -> bool:
        scene_ranges = getattr(self, "_last_scene_ranges", None)
        if not scene_ranges:
            raise ScenePlanError("sin _last_scene_ranges (fase media no reconcilió)")
        if len(scene_ranges) < 2:
            raise ScenePlanError("demasiado pocas escenas para distribuir")

        cfg = self.config
        fps = float(getattr(cfg, "FPS", 30) or 30)
        res = getattr(cfg, "VIDEO_RESOLUTION", None)
        if res and len(res) == 2:
            width, height = int(res[0]), int(res[1])
        else:
            width, height = 1920, 1080
        preset = str(getattr(cfg, "FFMPEG_PRESET", "veryfast") or "veryfast")

        seed = zlib.crc32(
            f"{self.canal}:{self.db_video_id}:{script.get('id')}".encode("utf-8")
        )

        manifests = build_manifests(
            scene_ranges, media_assets,
            fps=fps, width=width, height=height, seed=seed,
            zoom_min=float(getattr(cfg, "KEN_BURNS_ZOOM_MIN", 1.0) or 1.0),
            zoom_max=float(getattr(cfg, "KEN_BURNS_ZOOM_MAX", 1.08) or 1.08),
            encoding={"codec": "libx264", "crf": 16, "preset": preset, "pix_fmt": "yuv420p"},
        )

        seg_dir = Path(settings_mod.VIDEOS_DIR) / "segments" / str(
            self.db_video_id if self.db_video_id else job_id or "adhoc"
        )
        # ABSOLUTA obligatoria: el engine hace `fs.existsSync(p.src)` desde SU
        # cwd (control plane) y omite el push EN SILENCIO si el staging es
        # relativo → /work/in queda vacío y el worker falla con "manifest
        # ilegible". Resolver aquí garantiza que el push encuentra la escena.
        seg_dir = seg_dir.resolve()
        seg_dir.mkdir(parents=True, exist_ok=True)
        staging = seg_dir / "_dist_staging"
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True, exist_ok=True)

        scene_refs = []
        for i, manifest in enumerate(manifests):
            asset_path = str(media_assets[i].get("path") or "")
            scene_refs.append(stage_scene(str(staging), manifest, asset_path))

        run_id = sanitize_id(
            f"atube-render-{self.canal}-{self.db_video_id or job_id or 'x'}-{zlib.crc32(str(seed).encode()):x}"
        )
        # El exec-id determinista hace que el engine REUTILICE el resultado de una
        # corrida anterior (incluido un `failed`), sobre todo en pruebas. Un nonce
        # por corrida (AUTOTUBE_DIST_EXEC_NONCE) fuerza ejecución fresca.
        _nonce = os.environ.get("AUTOTUBE_DIST_EXEC_NONCE", "").strip()
        if _nonce:
            run_id = sanitize_id(f"{run_id}-{_nonce}")
        max_inflight = int(os.environ.get("AUTOTUBE_DIST_MAX_INFLIGHT", "0") or 0)
        if max_inflight <= 0:
            max_inflight = max(1, min(8, len(scene_refs)))
        threads = int(os.environ.get("AUTOTUBE_DIST_THREADS", "2") or 2)
        mem_mb = int(os.environ.get("AUTOTUBE_DIST_MEM_MB", "2048") or 2048)
        timeout_s = int(os.environ.get("AUTOTUBE_DIST_TIMEOUT_SEC", "600") or 600)

        params = {
            "stagingDir": str(staging),
            "scenes": scene_refs,
            "image": os.environ.get("AUTOTUBE_RENDER_IMAGE", "autotube-render:1"),
            "worker": os.environ.get(
                "AUTOTUBE_RENDER_WORKER", "pipeline_dist/scene_worker.py"
            ),
            "threads": threads,
            "memMb": mem_mb,
            "requiresTags": [
                t.strip() for t in os.environ.get("AUTOTUBE_RENDER_TAGS", "render").split(",")
                if t.strip()
            ],
        }

        self._emit_progress(62, "video", f"Render distribuido: {len(scene_refs)} escenas")
        logger.info("[%s] Dist render: %d escenas, inflight=%d, %dx%d@%gfps",
                    self.canal, len(scene_refs), max_inflight, width, height, fps)

        exec_id = dsl_client.submit(
            "autotube-render-scene", params,
            exec_id=run_id,
            label=f"autotube render {self.canal}",
            max_inflight=max_inflight,
            max_attempts=int(os.environ.get("AUTOTUBE_DIST_MAX_ATTEMPTS", "3") or 3),
            deadline_sec=int(os.environ.get("AUTOTUBE_DIST_DEADLINE_SEC", "0") or 0) or None,
            max_units=len(scene_refs) + 16,
            excluded_nodes=_dist_excluded_nodes(),
            req={"cores": threads, "memMb": mem_mb},
        )
        logger.info("[%s] Dist render exec=%s (spool)", self.canal, exec_id)

        def _progress(summary: dict) -> None:
            p = summary.get("progress") or {}
            acc = int(p.get("accepted") or 0)
            tot = len(scene_refs)
            if tot:
                self._emit_progress(62 + int(18 * acc / tot), "video",
                                    f"Escenas remotas {acc}/{tot}")

        summary = dsl_client.wait(
            exec_id,
            timeout=float(timeout_s) + 120.0,
            poll=2.0,
            progress_cb=_progress,
        )
        if summary.get("status") != "done":
            raise ScenePlanError(
                f"ejecución distribuida {summary.get('status')}: {summary.get('error')}"
            )

        scenes = dsl_client.accepted_scenes(summary)
        if len(scenes) != len(manifests):
            raise ScenePlanError(
                f"el motor devolvió {len(scenes)} escenas, esperaba {len(manifests)}"
            )

        by_key = {str(m["scene_key"]): m for m in manifests}
        placed: list[Path] = []
        try:
            for entry in scenes:
                key = str(entry.get("key"))
                manifest = by_key.get(key)
                if manifest is None:
                    raise ScenePlanError(f"escena inesperada en el resultado: {key}")
                out_dir = entry.get("outDir")
                filename = entry.get("filename") or "scene.mp4"
                if not out_dir:
                    raise ScenePlanError(f"escena {key} sin outDir")
                artifact = os.path.join(str(out_dir), str(filename))
                # El resumen del motor no trae el result.json completo; reconstruimos
                # los campos verificables que sí publicó `combine`.
                result = {
                    "ok": True,
                    "sha256": entry.get("sha256"),
                    "frames": entry.get("frames"),
                    "duration": entry.get("duration"),
                    "fps": entry.get("fps"),
                }
                ok, problems = validate_scene_result(manifest, artifact, result)
                if not ok:
                    raise ScenePlanError(f"escena {key} inválida: {'; '.join(problems)}")

                dest = seg_dir / SEGMENT_NAME.format(int(manifest["index"]))
                tmp = dest.with_suffix(".mp4.part")
                shutil.copy2(artifact, tmp)
                os.replace(tmp, dest)
                placed.append(dest)

            logger.info("[%s] Dist render OK: %d segmentos en %s",
                        self.canal, len(placed), seg_dir)
            return True
        except Exception:
            # Todo-o-nada: si algo falla, no dejamos segmentos parciales que
            # romperían el dedup del render local.
            for p in placed:
                try:
                    p.unlink(missing_ok=True)
                except OSError:
                    pass
            raise
        finally:
            if not _env_flag("AUTOTUBE_DIST_KEEP_STAGING", False):
                shutil.rmtree(staging, ignore_errors=True)
