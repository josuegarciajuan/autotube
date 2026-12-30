import { useState, useEffect, useMemo } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import {
  ShieldAlert,
  Shield,
  Clock,
  FileText,
  ChevronDown,
  ChevronUp,
  RefreshCw,
  ExternalLink,
  Wrench,
  AlertTriangle,
  CheckCircle2,
  TrendingUp,
  Ban,
  Radio,
  HelpCircle,
} from 'lucide-react'
import { api, parseApiDate, formatApiDate, formatTime, type AlertGroup, type AlertGroupItem } from '../../lib/api'
import { useQuotaStatus, useChannelRestrictions } from '../../hooks/useQueries'
import { classifyAlert, SIGNAL_LABELS, type AlertCategory } from '../../lib/alertCategories'
import ImprovementStatusStrip from '../monitor/ImprovementStatusStrip'

// Persistencia del plegado: guardamos el CONJUNTO de identidades de los avisos
// presentes cuando el usuario colapsó la tira. La auto-expansión solo se dispara
// si aparece una identidad que NO estaba (aviso realmente nuevo).
const LS_KEY = 'alertcenter_collapsed_ids_v5'
const EXPANDED_KEY = 'alertcenter_expanded_v3'

type Sev = 'critical' | 'blocked' | 'warning' | 'defensive' | 'ok'

interface ChannelRestriction {
  channel_id: number
  slug: string
  name: string
  verdict: { severity: Sev; label: string; detail: string }
  studio_scan: {
    status?: string
    channel?: string
    findings?: string[]
    scanned_at?: string | null
  } | null
  delivery_state: 'strike' | 'recovery' | 'normal'
  policy: { longs_per_day?: number | null; shorts_per_day?: number | null }
  internal: {
    blocked: boolean
    blocked_until: number | null
    restan_h: number
    strikes: number
    scope: string
    why: string
    freq_reduced: boolean
    phase: number
    phase_label: string
    phase_days_remaining: number | null
    next_transition_iso: string | null
    pending_publish_total: number
  }
  youtube: {
    checked_at: string | null
    shorts: { youtube_id: string; title: string; visibility: string; published_at: string | null; publish_at: string | null }[]
    videos: any[]
    age_restricted: any[]
    removed: any[]
    discrepancies: { type: string; youtube_id: string; title: string; publish_at?: string }[]
  }
}

interface QuotaProject {
  project_id: string
  account: string
  channels: string[]
  exhausted: boolean
  exhausted_at: string | null
  reset_at_utc: string | null
  remaining_hours: number | null
}

interface AlertCenterProps {
  onOpenReport: (channel: any) => void
}

type SignalKind = AlertCategory | 'global'

interface Signal {
  id: string
  kind: SignalKind
  label: string
  title: string
  channel: string
  video?: string
  source: string
  confidence: string
  timestamp: string
  firstSeen?: string
  lastSeen?: string
  occurrences?: number
  scope: string
  status: string
  effect: string
  /** Resumen legible de un grupo: entidades · avisos · última detección */
  summary?: string
  message?: string
  items?: AlertGroupItem[]
  entityCount?: number
}

function groupIsInfo(group: AlertGroup): boolean {
  const cat = (group.category || '').toLowerCase()
  return cat === 'info' || cat === 'informational' || cat === 'completed' || group.severity === 'info'
}

function groupKind(group: AlertGroup): SignalKind {
  if (groupIsInfo(group)) return 'info'
  const cat = (group.category || '').toLowerCase() as AlertCategory
  if (cat === 'strike' || cat === 'removal' || cat === 'internal' || cat === 'technical') return cat
  const first = group.items?.[0]
  if (first) return classifyAlert({ alert_type: first.alert_type, severity: first.severity })
  return 'technical'
}

// Cada GRUPO de alertas (una causa) se convierte en una única señal, nunca una
// fila por alerta cruda. El detalle de items queda plegado dentro de la señal.
function signalFromGroup(group: AlertGroup, channelNames: Map<number, string>): Signal {
  const kind = groupKind(group)
  const items = group.items || []
  const channelSet = new Set<string>()
  for (const item of items) {
    if (item.channel_id) channelSet.add(channelNames.get(item.channel_id) || `Canal ${item.channel_id}`)
  }
  const channelList = [...channelSet]
  const channel = channelList.length ? channelList.join(', ') : 'Todos los canales'
  const defaultSource: Record<SignalKind, string> = {
    removal: 'Reconciliador / YouTube',
    strike: 'Enforcement',
    internal: 'Política de Autotube',
    technical: 'Autotube',
    info: 'Autotube',
    global: 'Autotube',
  }
  const defaultConfidence: Record<SignalKind, string> = {
    removal: 'No confirmada',
    strike: 'Explícita',
    internal: 'Determinista',
    technical: 'Directa',
    info: 'Informativa',
    global: 'Confirmada',
  }
  const latest = fmtDate(group.latest_at) || 'sin fecha'
  const entityUnit = group.entity_count === 1 ? 'vídeo/entidad' : 'vídeos/entidades'
  const alertUnit = group.count === 1 ? 'aviso' : 'avisos'
  const summary = `${group.entity_count} ${entityUnit} · ${group.count} ${alertUnit} · última ${latest}`
  const allResolved = items.length > 0 && items.every(item => item.resolved)
  const status = kind === 'info' ? 'Completado' : allResolved ? 'Resuelto' : 'Activo'
  const video = group.entity_count === 1 ? (items[0]?.entity_title || undefined) : undefined

  return {
    id: `group:${group.key}`,
    kind,
    label: SIGNAL_LABELS[kind],
    title: group.label,
    channel,
    video: video || undefined,
    source: defaultSource[kind],
    confidence: defaultConfidence[kind],
    timestamp: group.latest_at,
    firstSeen: group.first_at,
    lastSeen: group.latest_at,
    occurrences: group.count,
    entityCount: group.entity_count,
    scope: channelSet.size ? `Canal ${channel}` : 'Global',
    status,
    effect: summary,
    summary,
    message: group.message || undefined,
    items,
  }
}

function signalFromRemoval(channel: ChannelRestriction): Signal | null {
  const item = channel.youtube.removed[0]
  if (!item) return null
  return {
    id: `removal:${channel.channel_id}:${item.youtube_id}`,
    kind: 'removal',
    label: 'Retirada no confirmada',
    title: item.title || 'Vídeo sin disponibilidad',
    channel: channel.name || channel.slug,
    video: item.title || undefined,
    source: 'Reconciliador / YouTube',
    confidence: 'No confirmada',
    timestamp: channel.youtube.checked_at || '',
    scope: `Canal ${channel.name || channel.slug}`,
    status: 'Requiere revisión',
    effect: 'No se etiqueta como strike; revisar en YouTube Studio',
  }
}

function fmtRestan(restan_h: number): string {
  if (restan_h <= 0) return 'expirado'
  if (restan_h >= 24) {
    const d = Math.floor(restan_h / 24)
    const h = Math.round(restan_h % 24)
    return `~${d}d ${h}h`
  }
  return `~${restan_h.toFixed(1)}h`
}

function fmtDate(iso: string | number | null | undefined): string {
  if (!iso) return ''
  try {
    const d = typeof iso === 'number' ? new Date(iso * 1000) : parseApiDate(iso)
    return d ? formatApiDate(typeof iso === 'number' ? new Date(iso * 1000).toISOString() : iso, { day: '2-digit', month: 'short', hour: '2-digit', minute: '2-digit' }) : ''
  } catch {
    return ''
  }
}

const VIS_LABEL: Record<string, { text: string; cls: string }> = {
  public: { text: 'Público', cls: 'bg-emerald-500/15 text-emerald-300 border-emerald-500/30' },
  scheduled: { text: 'Programado', cls: 'bg-sky-500/15 text-sky-300 border-sky-500/30' },
  private: { text: 'Privado', cls: 'bg-amber-500/15 text-amber-300 border-amber-500/30' },
  age_restricted: { text: 'Restricción edad', cls: 'bg-red-500/15 text-red-300 border-red-500/30' },
  removed: { text: 'Eliminado', cls: 'bg-red-500/20 text-red-200 border-red-500/40' },
  unavailable: { text: 'No disponible', cls: 'bg-red-500/15 text-red-300 border-red-500/30' },
}

// Paleta por severidad del veredicto único.
const SEV: Record<Sev, { chip: string; card: string }> = {
  critical: { chip: 'bg-red-500/20 text-red-200 border-red-500/40', card: 'border-red-500/40' },
  blocked: { chip: 'bg-red-500/15 text-red-300 border-red-500/30', card: 'border-red-500/30' },
  warning: { chip: 'bg-amber-500/15 text-amber-300 border-amber-500/30', card: 'border-amber-500/30' },
  defensive: { chip: 'bg-cyan-500/15 text-cyan-300 border-cyan-500/30', card: 'border-cyan-500/30' },
  ok: { chip: 'bg-emerald-500/15 text-emerald-300 border-emerald-500/30', card: 'border-emerald-500/30' },
}

const ACTIONABLE: Sev[] = ['critical', 'blocked', 'warning']

export default function AlertCenter({ onOpenReport }: AlertCenterProps) {
  const [expanded, setExpanded] = useState<boolean>(() => localStorage.getItem(EXPANDED_KEY) !== '0')
  const [collapsedIds, setCollapsedIds] = useState<Set<string>>(() => {
    try {
      const raw = JSON.parse(localStorage.getItem(LS_KEY) || '[]')
      return new Set(Array.isArray(raw) ? raw.filter((x: unknown) => typeof x === 'string') : [])
    } catch { return new Set() }
  })
  const [busy, setBusy] = useState<number | null>(null)
  const [applyingAll, setApplyingAll] = useState(false)
  const [sessionWarnings, setSessionWarnings] = useState<{ account: string; channels: string[] }[]>([])
  const [monitorGroups, setMonitorGroups] = useState<AlertGroup[]>([])
  // Totales reales devueltos por la API de grupos (sin límite de filas).
  const [monitorTotals, setMonitorTotals] = useState<{ total_groups: number; total_alerts: number } | null>(null)
  const { data: restrictions, refetch: refetchRestrictions } = useChannelRestrictions()
  const queryClient = useQueryClient()
  const { data: quotaStatus } = useQuotaStatus()

  const channels: ChannelRestriction[] = useMemo(
    () => (restrictions?.channels as ChannelRestriction[]) || [],
    [restrictions],
  )

  // Solo los canales con un problema REAL (crítico/bloqueo/advertencia) son alerta.
  const actionable = useMemo(
    () => channels.filter(c => ACTIONABLE.includes(c?.verdict?.severity)),
    [channels],
  )
  // Canales en modo defensivo de política (informativos, NO alerta).
  const defensive = useMemo(
    () => channels.filter(c => c?.verdict?.severity === 'defensive'),
    [channels],
  )

  const channelNames = useMemo(
    () => new Map(channels.map(c => [c.channel_id, c.name || c.slug])),
    [channels],
  )

  useEffect(() => {
    let cancelled = false
    api.getMonitorAlertGroups('active')
      .then(data => {
        if (cancelled) return
        setMonitorGroups(data.groups || [])
        setMonitorTotals({
          total_groups: typeof data.total_groups === 'number' ? data.total_groups : (data.groups || []).length,
          total_alerts: typeof data.total_alerts === 'number' ? data.total_alerts : 0,
        })
      })
      .catch(() => {
        if (cancelled) return
        setMonitorGroups([])
        setMonitorTotals(null)
      })
    return () => { cancelled = true }
  }, [restrictions?.generated_at])

  // Las señales se separan en incidencias (técnicas, retiradas, strikes y
  // protección interna) e informativas/completadas. Solo las primeras cuentan
  // como aviso de estado y pueden disparar la auto-expansión.
  const { incidentSignals, infoSignals } = useMemo(() => {
    const fromAlerts = monitorGroups.map(g => signalFromGroup(g, channelNames))
    const observedRemovals = channels
      .map(signalFromRemoval)
      .filter((signal): signal is Signal => signal !== null)
    const internalSignals = channels
      .filter(c => c.internal.blocked || c.internal.freq_reduced || c.delivery_state !== 'normal')
      .map(c => ({
        id: `internal:${c.channel_id}`,
        kind: 'internal' as const,
        label: SIGNAL_LABELS.internal,
        title: c.verdict.label,
        channel: c.name || c.slug,
        source: 'Política de Autotube',
        confidence: 'Determinista',
        timestamp: restrictions?.generated_at || '',
        scope: `Canal ${c.name || c.slug}`,
        status: c.internal.blocked ? 'Activo' : 'Vigente',
        effect: c.verdict.detail,
      }))
    const merged = [...fromAlerts, ...observedRemovals, ...internalSignals]
      .filter((signal, index, all) => all.findIndex(item => item.id === signal.id) === index)
    return {
      incidentSignals: merged.filter(s => s.kind !== 'info'),
      infoSignals: merged.filter(s => s.kind === 'info'),
    }
  }, [monitorGroups, channelNames, channels, restrictions?.generated_at])

  const quotaProjects: QuotaProject[] = useMemo(() => {
    const list: QuotaProject[] = Array.isArray((quotaStatus as any)?.projects)
      ? (quotaStatus as any).projects.filter((p: QuotaProject) => p.exhausted)
      : []
    if (list.length > 0) return list
    if ((quotaStatus as any)?.exhausted) {
      return [{
        project_id: '', account: '', channels: [], exhausted: true,
        exhausted_at: (quotaStatus as any).exhausted_at ?? null,
        reset_at_utc: (quotaStatus as any).reset_at_utc ?? null,
        remaining_hours: (quotaStatus as any).remaining_hours ?? null,
      }]
    }
    return []
  }, [quotaStatus])

  useEffect(() => {
    const check = async () => {
      try {
        const data = await api.getBrowserSessionStatus()
        const expired = (data.accounts || [])
          .filter((a: any) => a.status === 'expired')
          .map((a: any) => ({ account: a.account, channels: a.channels }))
        setSessionWarnings(expired)
      } catch { /* servidor reiniciándose */ }
    }
    check()
    const iv = setInterval(check, 5 * 60 * 1000)
    return () => clearInterval(iv)
  }, [])

  const globalSignals = useMemo<Signal[]>(() => [
    ...quotaProjects.map(p => ({
      id: `quota:${p.project_id || p.account || 'global'}`,
      kind: 'global' as const,
      label: 'Riesgo global',
      title: 'Cuota YouTube API agotada',
      channel: p.channels.length ? p.channels.join(', ') : 'Todos los canales',
      source: 'Cuota del proyecto GCP',
      confidence: 'Confirmada por API',
      timestamp: p.exhausted_at || '',
      scope: p.project_id || 'Proyecto compartido',
      status: 'Activo',
      effect: p.reset_at_utc ? `Operaciones API limitadas hasta ${fmtDate(p.reset_at_utc)}` : 'Operaciones API limitadas',
    })),
    ...sessionWarnings.map(w => ({
      id: `session:${w.account}`,
      kind: 'global' as const,
      label: 'Riesgo global',
      title: 'Sesión de navegador caducada',
      channel: w.channels.length ? w.channels.join(', ') : 'Todos los canales',
      source: 'Estado del navegador',
      confidence: 'Confirmada',
      timestamp: '',
      scope: `Cuenta ${w.account}`,
      status: 'Activo',
      effect: 'Acciones de Studio pueden quedar bloqueadas',
    })),
  ], [quotaProjects, sessionWarnings])

  const allSignals = useMemo(() => [...incidentSignals, ...globalSignals], [incidentSignals, globalSignals])
  // Solo incidencias reales cuentan como "avisos de estado"; los informativos
  // (completados, heartbeats, checkpoints) no inflan el total.
  const totalAvisos = Math.max(allSignals.length, actionable.length)

  // Identidades de los avisos actuales (para auto-expansión solo ante algo nuevo).
  const currentIds = useMemo(() => {
    const ids = new Set<string>()
    for (const c of actionable) ids.add(`ch:${c.channel_id}:${c.verdict.severity}`)
    for (const p of quotaProjects) ids.add(`quota:${p.project_id || 'x'}:${p.account || 'x'}`)
    for (const s of sessionWarnings) ids.add(`session:${s.account}`)
    for (const signal of allSignals) ids.add(signal.id)
    return [...ids].sort()
  }, [actionable, quotaProjects, sessionWarnings, allSignals])

  useEffect(() => {
    if (collapsedIds.size === 0) return
    if (currentIds.some(id => !collapsedIds.has(id))) {
      setExpanded(true)
      localStorage.setItem(EXPANDED_KEY, '1')
    }
  }, [currentIds, collapsedIds])

  function handleToggle() {
    setExpanded(prev => {
      const next = !prev
      localStorage.setItem(EXPANDED_KEY, next ? '1' : '0')
      if (!next) {
        setCollapsedIds(new Set(currentIds))
        localStorage.setItem(LS_KEY, JSON.stringify(currentIds))
      } else {
        setCollapsedIds(new Set())
        localStorage.removeItem(LS_KEY)
      }
      return next
    })
  }

  async function handleRefresh() {
    setBusy(0)
    try {
      // Antes se hacía una petición suelta cuyo resultado se descartaba: el
      // botón "refrescaba" sin actualizar la tarjeta. Refrescamos la caché de
      // React Query (restricciones + alertas persistidas).
      await Promise.all([
        refetchRestrictions(),
        queryClient.invalidateQueries({ queryKey: ['channel-restrictions'] }),
      ])
      const data = await api.getMonitorAlertGroups('active')
      setMonitorGroups(data.groups || [])
      setMonitorTotals({
        total_groups: typeof data.total_groups === 'number' ? data.total_groups : (data.groups || []).length,
        total_alerts: typeof data.total_alerts === 'number' ? data.total_alerts : 0,
      })
    } catch { /* noop */ }
    setBusy(null)
  }

  async function handleRestore(c: ChannelRestriction) {
    setBusy(c.channel_id)
    try { await api.restoreSpamFrequency(c.channel_id); await handleRefresh() } catch { /* noop */ }
    setBusy(null)
  }

  async function handleUnblock(c: ChannelRestriction) {
    if (!window.confirm(`¿Desbloquear ${c.name || c.slug}? Solo si verificaste en YouTube Studio que la penalización cesó.`)) return
    setBusy(c.channel_id)
    try { await api.unblockSpamChannel(c.channel_id); await handleRefresh() } catch { /* noop */ }
    setBusy(null)
  }

  async function handleApplyAll() {
    if (applyingAll) return
    setApplyingAll(true)
    try { await api.applyResumePhases(); await handleRefresh() } catch { /* noop */ }
    setApplyingAll(false)
  }

  async function handleStudioScan(c: ChannelRestriction) {
    if (!window.confirm(`¿Escanear YouTube Studio de ${c.name || c.slug}? Abrirá Studio con el perfil de la cuenta para leer restricciones reales.`)) return
    setBusy(c.channel_id)
    try { await api.studioScan(c.channel_id); await handleRefresh() } catch { /* noop */ }
    setBusy(null)
  }

  // Si no hay ningún problema real, la barra no debe ocupar espacio.
  if (totalAvisos === 0) return null

  const sevRank: Sev[] = ['critical', 'blocked', 'warning', 'defensive', 'ok']
  const maxSev = (actionable[0]?.verdict?.severity || 'defensive')
  const barTone = maxSev === 'critical' || maxSev === 'blocked'
    ? 'from-red-500/15 via-red-500/5 to-transparent border-red-500/25'
    : maxSev === 'warning'
      ? 'from-amber-500/15 via-amber-500/5 to-transparent border-amber-500/25'
      : 'from-sky-500/15 via-sky-500/5 to-transparent border-sky-500/25'

  return (
    <div className={`flex-shrink-0 border-b bg-gradient-to-r ${barTone} animate-fade-in`}>
      {/* ── Fila de resumen ── */}
      <button
        onClick={handleToggle}
        className="w-full flex items-center gap-2.5 px-4 py-1.5 text-xs hover:bg-white/[0.03] transition-colors text-left"
        aria-expanded={expanded}
      >
        <ShieldAlert size={15} className={`${maxSev === 'critical' || maxSev === 'blocked' ? 'text-neon-red' : 'text-amber-400'} flex-shrink-0`} />
        <span className="font-semibold text-gray-200 whitespace-nowrap">
          {totalAvisos} aviso{totalAvisos !== 1 ? 's' : ''} de estado
        </span>

        {/* Un chip por canal con su veredicto único */}
        <span className="flex items-center gap-1.5 flex-wrap min-w-0">
          {actionable.map(c => {
            const sev = SEV[c.verdict.severity] || SEV.warning
            return (
              <span key={c.channel_id} className={`px-1.5 py-0.5 rounded border font-medium whitespace-nowrap ${sev.chip}`}>
                {c.name || c.slug} · {c.verdict.label}
              </span>
            )
          })}
          {defensive.length > 0 && (
            <span className="px-1.5 py-0.5 rounded border border-cyan-500/30 bg-cyan-500/10 text-cyan-300 font-medium whitespace-nowrap">
              {defensive.length} en modo defensivo
            </span>
          )}
          {quotaProjects.length > 0 && (
            <span className="px-1.5 py-0.5 rounded bg-blue-500/15 text-blue-300 border border-blue-500/30 font-medium whitespace-nowrap">
              {quotaProjects.length} sin cuota
            </span>
          )}
          {sessionWarnings.length > 0 && (
            <span className="px-1.5 py-0.5 rounded bg-amber-500/15 text-amber-300 border border-amber-500/30 font-medium whitespace-nowrap">
              {sessionWarnings.length} sesión{sessionWarnings.length > 1 ? 'es' : ''} caducada{sessionWarnings.length > 1 ? 's' : ''}
            </span>
          )}
          {infoSignals.length > 0 && (
            <span className="px-1.5 py-0.5 rounded bg-emerald-500/10 text-emerald-300 border border-emerald-500/25 font-medium whitespace-nowrap">
              {infoSignals.length} informativo{infoSignals.length !== 1 ? 's' : ''}
            </span>
          )}
        </span>

        <span className="ml-auto flex items-center gap-1.5 text-gray-400 whitespace-nowrap flex-shrink-0">
          {restrictions?.generated_at && (
            <span className="hidden md:inline text-[10px] text-gray-500">
              verific. {fmtDate(restrictions.generated_at)}
            </span>
          )}
          <button
            onClick={(e) => { e.stopPropagation(); handleRefresh() }}
            title="Refrescar estado real (0 cuota)"
            className="p-1 rounded hover:bg-white/10 text-gray-400"
          >
            <RefreshCw size={13} className={busy === 0 ? 'animate-spin' : ''} />
          </button>
          {expanded ? 'Ver menos' : 'Ver detalle'}
          {expanded ? <ChevronUp size={14} /> : <ChevronDown size={14} />}
        </span>
      </button>

      {/* ── Panel expandido ── */}
      {expanded && (
        <div className="px-4 pb-3 pt-1 space-y-3 max-h-[60vh] overflow-y-auto animate-fade-in">

          {/* Avisos de estado de las mejoras del plan (F9): informativo, no
              son strikes ni enforcement. */}
          <ImprovementStatusStrip />

          {/* Registro de señales: cada origen tiene una etiqueta propia. En
              particular, una retirada observada nunca se presenta como strike
              y un error técnico nunca se presenta como enforcement. */}
          {allSignals.length > 0 && (
            <section aria-labelledby="alert-center-signals" className="rounded-lg border border-surface-border px-3 py-2 bg-dark-800/60">
              <div className="flex items-center gap-2 flex-wrap">
                <HelpCircle size={14} className="text-gray-300" />
                <h2 id="alert-center-signals" className="font-semibold text-sm text-gray-200">Señales y eventos</h2>
                <span className="text-[10px] text-gray-500">evidencia separada de la protección interna</span>
                {monitorTotals && (
                  <span className="ml-auto text-[10px] text-gray-500 whitespace-nowrap">
                    {monitorGroups.length < monitorTotals.total_groups
                      ? `mostrando ${monitorGroups.length} de ${monitorTotals.total_groups} causas`
                      : `${monitorTotals.total_groups} causa${monitorTotals.total_groups !== 1 ? 's' : ''}`}
                    {' · '}{monitorTotals.total_alerts} aviso{monitorTotals.total_alerts !== 1 ? 's' : ''}
                  </span>
                )}
              </div>
              <div className="mt-2 space-y-2">
                {allSignals.map(signal => <SignalRow key={signal.id} signal={signal} />)}
              </div>
            </section>
          )}

          {/* Información y completados: no son incidencias ni cuentan en el total. */}
          {infoSignals.length > 0 && (
            <section aria-labelledby="alert-center-info" className="rounded-lg border border-emerald-500/20 px-3 py-2 bg-dark-800/50">
              <div className="flex items-center gap-2 flex-wrap">
                <CheckCircle2 size={14} className="text-emerald-300 flex-shrink-0" />
                <h2 id="alert-center-info" className="font-semibold text-sm text-emerald-200">Información y completados</h2>
                <span className="text-[10px] text-gray-500">no cuentan como incidencia activa</span>
              </div>
              <div className="mt-2 space-y-2">
                {infoSignals.map(signal => <SignalRow key={signal.id} signal={signal} />)}
              </div>
            </section>
          )}

          {/* 1. Alertas activas (canales con problema real) */}
          {actionable.length > 0 && (
            <div className="rounded-lg border border-red-500/25 px-3 py-2 bg-dark-800/60">
              <div className="flex items-center gap-2 flex-wrap">
                <ShieldAlert size={14} className="text-red-400 flex-shrink-0" />
                <span className="font-semibold text-sm text-red-200">Alertas activas</span>
                <span className="text-[10px] text-gray-500">{actionable.length} canal(es) requieren atención</span>
              </div>

              <div className="mt-2 space-y-2">
                {actionable.map(c => (
                  <ChannelCard
                    key={c.channel_id}
                    c={c}
                    onOpenReport={onOpenReport}
                    busy={busy === c.channel_id}
                    onRestore={() => handleRestore(c)}
                    onUnblock={() => handleUnblock(c)}
                    onStudioScan={() => handleStudioScan(c)}
                  />
                ))}
              </div>
            </div>
          )}

          {/* 2. Modo defensivo (política, informativo, no es alerta) */}
          {defensive.length > 0 && (
            <div className="rounded-lg border border-cyan-500/20 px-3 py-2 bg-dark-800/50">
              <div className="flex items-center gap-2 flex-wrap">
                <Shield size={14} className="text-cyan-300 flex-shrink-0" />
                <span className="font-semibold text-sm text-cyan-200">Modo defensivo (política vigente)</span>
                <span className="text-[10px] text-gray-500">no es una sanción real; es la cadencia anti-spam actual</span>
                {defensive.some(c => c.internal.freq_reduced) && (
                  <button
                    onClick={handleApplyAll}
                    disabled={applyingAll}
                    className="ml-auto flex items-center gap-1.5 px-2.5 py-1 text-[11px] bg-cyan-500/15 text-cyan-200 border border-cyan-500/30 rounded-md hover:bg-cyan-500 hover:text-dark-900 transition-all disabled:opacity-50"
                  >
                    {applyingAll ? <RefreshCw size={12} className="animate-spin" /> : <TrendingUp size={12} />}
                    Re-aplicar fases
                  </button>
                )}
              </div>

              <div className="mt-2 space-y-1.5">
                {defensive.map(c => {
                  const sev = SEV[c.verdict.severity]
                  return (
                    <div key={c.channel_id} className={`rounded-md border ${sev.card} px-3 py-1.5 bg-dark-900/30`}>
                      <div className="flex items-center gap-2 flex-wrap">
                        <span className="font-semibold text-sm text-gray-100">{c.name || c.slug}</span>
                        <code className="text-[10px] text-gray-500 bg-dark-700 px-1 py-0.5 rounded">{c.slug}</code>
                        <span className={`px-1.5 py-0.5 rounded text-[10px] font-bold border ${sev.chip}`}>{c.verdict.label}</span>
                        {c.internal.strikes > 0 && (
                          <span className="px-1.5 py-0.5 rounded text-[10px] font-bold bg-red-500/10 text-red-300 border border-red-500/20">
                            Historial de enforcement: {c.internal.strikes}
                          </span>
                        )}
                      </div>
                      <div className="mt-0.5 text-xs text-gray-400">{c.verdict.detail}</div>
                    </div>
                  )
                })}
              </div>
            </div>
          )}

          {/* 3. Cuota y sesiones */}
          {(quotaProjects.length > 0 || sessionWarnings.length > 0) && (
            <div className="rounded-lg border border-blue-500/25 px-3 py-2 bg-dark-800/60">
              <div className="flex items-center gap-2 flex-wrap">
                <Shield size={14} className="text-blue-300 flex-shrink-0" />
                <span className="font-semibold text-sm text-blue-200">Cuota y sesiones (no es restricción de contenido)</span>
              </div>
              <div className="mt-2 space-y-1.5">
                {quotaProjects.map(p => {
                  const label = p.account || p.project_id || 'cuenta'
                  const pReset = p.reset_at_utc ? (formatTime(p.reset_at_utc) || '—') : null
                  return (
                    <div key={p.project_id || label} className="flex items-center gap-2 flex-wrap text-xs">
                      <AlertTriangle size={12} className="text-blue-300" />
                      <span className="text-blue-200 font-medium">Cuota YouTube API agotada</span>
                      <code className="text-[10px] text-gray-400 bg-dark-700 px-1 py-0.5 rounded">{label}</code>
                      {p.channels.length > 0 && <span className="text-[11px] text-gray-500">({p.channels.join(', ')})</span>}
                      <span className="ml-auto flex items-center gap-1 text-blue-300">
                        <Clock size={12} />
                        {pReset ? `Recarga a las ${pReset}` : 'Recarga a medianoche PT'}
                        {p.remaining_hours != null && p.remaining_hours > 0 && (
                          <span className="text-blue-200/70">(~{p.remaining_hours.toFixed(1)}h)</span>
                        )}
                      </span>
                    </div>
                  )
                })}
                {sessionWarnings.map(w => (
                  <div key={w.account} className="flex items-center gap-2 flex-wrap text-xs">
                    <AlertTriangle size={12} className="text-amber-400" />
                    <span className="text-amber-200 font-medium">Sesión de navegador caducada</span>
                    <code className="text-[10px] text-gray-400 bg-dark-700 px-1 py-0.5 rounded">{w.account}</code>
                    {w.channels.length > 0 && <span className="text-[11px] text-gray-500">({w.channels.join(', ')})</span>}
                    <span className="ml-auto flex items-center gap-1.5 text-[11px] text-gray-400">
                      <ExternalLink size={11} />
                      <code className="bg-dark-700 px-1.5 py-0.5 rounded text-amber-200">
                        python3 scripts/yt_browser_login.py --account {w.account}
                      </code>
                    </span>
                  </div>
                ))}
              </div>
            </div>
          )}

          {/* Leyenda (visibilidad de shorts, dentro del detalle) */}
          <div className="text-[10px] text-gray-500 flex flex-wrap gap-x-3 gap-y-1 px-1">
            <span className="flex items-center gap-1"><CheckCircle2 size={11} className="text-emerald-400" /> Público</span>
            <span className="flex items-center gap-1"><Clock size={11} className="text-sky-300" /> Programado</span>
            <span className="flex items-center gap-1"><AlertTriangle size={11} className="text-amber-300" /> Privado/desconocido</span>
            <span className="flex items-center gap-1"><Ban size={11} className="text-red-300" /> Eliminado / restricción edad</span>
          </div>
        </div>
      )}
    </div>
  )
}

// ── Tarjeta de un canal con problema real: un veredicto + detalle colapsable ──
interface ChannelCardProps {
  c: ChannelRestriction
  busy: boolean
  onOpenReport: (channel: any) => void
  onRestore: () => void
  onUnblock: () => void
  onStudioScan: () => void
}

function ChannelCard({ c, busy, onOpenReport, onRestore, onUnblock, onStudioScan }: ChannelCardProps) {
  const sev = SEV[c.verdict.severity] || SEV.warning
  const findings = c.studio_scan?.findings || []
  const lastScan = c.studio_scan?.scanned_at

  return (
    <div className={`rounded-md border ${sev.card} px-3 py-2 bg-dark-900/40`}>
      {/* Cabecera: canal + UN veredicto */}
      <div className="flex items-center gap-2 flex-wrap">
        <span className="font-semibold text-sm text-gray-100">{c.name || c.slug}</span>
        <code className="text-[10px] text-gray-500 bg-dark-700 px-1 py-0.5 rounded">{c.slug}</code>
        <span className={`px-1.5 py-0.5 rounded text-[10px] font-bold border ${sev.chip}`}>{c.verdict.label}</span>
        {c.internal.strikes > 0 && (
          <span className="px-1.5 py-0.5 rounded text-[10px] font-bold bg-red-500/15 text-red-300 border border-red-500/30">
            Historial de enforcement: {c.internal.strikes}
          </span>
        )}
      </div>

      {/* Una línea de resumen del estado real */}
      <div className="mt-1.5 text-xs text-gray-300">{c.verdict.detail}</div>

      {/* Detalle interno colapsable (oculto por defecto) */}
      <details className="mt-1.5">
        <summary className="cursor-pointer text-[11px] text-gray-400 hover:text-gray-200 select-none">
          Detalle interno
        </summary>
        <div className="mt-1.5 space-y-1.5 text-[11px] text-gray-400">
          {c.internal.blocked && (
            <div className="flex items-center gap-1.5">
              <Clock size={12} className="text-red-300" />
              Bloqueo interno hasta {fmtDate(c.internal.blocked_until)} (~{fmtRestan(c.internal.restan_h)})
            </div>
          )}
          {c.internal.freq_reduced && (
            <div className="flex items-center gap-1.5 text-gray-400">
              <AlertTriangle size={12} />
              Histórico: la frecuencia de publicación estuvo rebajada por spam (ya no limita la cadencia actual).
            </div>
          )}
          {c.internal.phase > 0 && (
            <div className="flex items-center gap-1.5 text-gray-400">
              <TrendingUp size={12} />
              Histórico: plan de reanudación ({c.internal.phase_label}).
              {c.internal.phase_days_remaining != null ? ` quedan ${c.internal.phase_days_remaining} día(s)` : ''}
            </div>
          )}
          {c.internal.why && <div className="text-gray-500">⚠️ {c.internal.why}</div>}

          {/* Hallazgos reales de Studio */}
          {findings.length > 0 && (
            <div>
              <span className="font-medium text-amber-300/80">Hallazgos de Studio{lastScan ? ` (${fmtDate(lastScan)})` : ''}:</span>
              <ul className="mt-1 space-y-0.5">
                {findings.map((f, i) => (
                  <li key={i} className="bg-dark-700/50 px-1.5 py-0.5 rounded text-gray-300">{f}</li>
                ))}
              </ul>
            </div>
          )}

          {/* Discrepancias BD vs YouTube */}
          {c.youtube.discrepancies.length > 0 && (
            <div className="flex flex-wrap gap-1.5">
              <span className="font-medium text-amber-300/80">Discrepancias BD↔YouTube:</span>
              {c.youtube.discrepancies.map((d, i) => (
                <span key={i} className="bg-dark-700 px-1.5 py-0.5 rounded text-gray-300">
                  {d.type.endsWith('_removed')
                    ? '⚠ BD dice publicado pero está ELIMINADO'
                    : d.type.endsWith('_age_restricted')
                      ? '⚠ BD dice publicado pero tiene RESTRICCIÓN DE EDAD'
                      : 'BD dice publicado pero YouTube lo tiene programado/privado'}
                  {d.publish_at ? ` · ${fmtDate(d.publish_at)}` : ''} · {d.title}
                </span>
              ))}
            </div>
          )}

          {/* Estado real de los shorts recientes */}
          {c.youtube.shorts.length > 0 && (
            <div className="flex flex-wrap gap-1">
              {c.youtube.shorts.slice(0, 8).map(s => {
                const vl = VIS_LABEL[s.visibility] || { text: s.visibility || '?', cls: 'bg-gray-500/15 text-gray-400 border-gray-500/30' }
                return (
                  <span key={s.youtube_id} className={`px-1 py-0.5 rounded border ${vl.cls}`} title={s.title}>
                    {vl.text}
                  </span>
                )
              })}
              {c.youtube.checked_at && (
                <span className="text-gray-500 px-1">verific. {fmtDate(c.youtube.checked_at)}</span>
              )}
            </div>
          )}
        </div>
      </details>

      {/* Acciones contextuales */}
      <div className="mt-2 flex items-center gap-2 flex-wrap">
        <button
          onClick={() => onOpenReport(c)}
          className="flex items-center gap-1.5 px-2.5 py-1 text-[11px] bg-red-500/15 text-red-200 border border-red-500/30 rounded-md hover:bg-red-500 hover:text-white transition-all"
        >
          <FileText size={12} /> Informe
        </button>
        <button
          onClick={onStudioScan}
          disabled={busy}
          className="flex items-center gap-1.5 px-2.5 py-1 text-[11px] bg-dark-600 text-gray-300 border border-surface-border rounded-md hover:bg-dark-500 transition-all disabled:opacity-50"
        >
          <Radio size={12} /> Escanear Studio
        </button>
        {c.internal.freq_reduced && (
          <button
            onClick={onRestore}
            disabled={busy}
            className="flex items-center gap-1.5 px-2.5 py-1 text-[11px] bg-amber-500/15 text-amber-200 border border-amber-500/30 rounded-md hover:bg-amber-500 hover:text-dark-900 transition-all disabled:opacity-50"
          >
            {busy ? <RefreshCw size={12} className="animate-spin" /> : <Wrench size={12} />}
            Restaurar frecuencia
          </button>
        )}
        {c.internal.blocked && (
          <button
            onClick={onUnblock}
            disabled={busy}
            className="flex items-center gap-1.5 px-2.5 py-1 text-[11px] bg-dark-600 text-gray-300 border border-surface-border rounded-md hover:bg-dark-500 transition-all disabled:opacity-50"
          >
            Desbloquear (verificado)
          </button>
        )}
      </div>
    </div>
  )
}

function SignalRow({ signal }: { signal: Signal }) {
  const styles: Record<SignalKind, { border: string; badge: string }> = {
    removal: { border: 'border-amber-500/30', badge: 'bg-amber-500/15 text-amber-200 border-amber-500/30' },
    strike: { border: 'border-red-500/35', badge: 'bg-red-500/15 text-red-200 border-red-500/35' },
    internal: { border: 'border-cyan-500/25', badge: 'bg-cyan-500/10 text-cyan-200 border-cyan-500/25' },
    technical: { border: 'border-orange-500/25', badge: 'bg-orange-500/10 text-orange-200 border-orange-500/25' },
    info: { border: 'border-emerald-500/20', badge: 'bg-emerald-500/10 text-emerald-200 border-emerald-500/25' },
    global: { border: 'border-sky-500/25', badge: 'bg-sky-500/10 text-sky-200 border-sky-500/25' },
  }
  const style = styles[signal.kind]
  const firstSeen = signal.firstSeen || signal.timestamp
  const lastSeen = signal.lastSeen || signal.timestamp
  const isAggregated = (signal.occurrences ?? 0) > 1 || (!!firstSeen && !!lastSeen && firstSeen !== lastSeen)
  return (
    <article className={`rounded-md border ${style.border} bg-dark-900/35 px-3 py-2`}>
      <div className="flex items-start gap-2 flex-wrap">
        <span className={`px-1.5 py-0.5 rounded border text-[10px] font-bold ${style.badge}`}>{signal.label}</span>
        <span className="font-medium text-sm text-gray-100 min-w-0">{signal.title}</span>
        {signal.occurrences != null && signal.occurrences > 0 && (
          <span className="px-1.5 py-0.5 rounded bg-dark-700 text-[10px] text-gray-300 whitespace-nowrap">
            ×{signal.occurrences} aviso{signal.occurrences !== 1 ? 's' : ''}
          </span>
        )}
        {isAggregated && lastSeen && (
          <span className="text-[10px] text-gray-500 whitespace-nowrap">
            actualizada {fmtDate(lastSeen)}
          </span>
        )}
        <span className="ml-auto text-[10px] text-gray-500">{signal.status}</span>
      </div>
      {signal.summary && (
        <div className="mt-1 text-[11px] text-gray-400">
          {signal.summary}
        </div>
      )}
      {signal.message && (!signal.items || signal.items.length === 0) && (
        <div className="mt-1 text-[11px] text-gray-400">{signal.message}</div>
      )}
      {signal.items && signal.items.length > 0 && (
        <details className="mt-1.5">
          <summary className="cursor-pointer text-[11px] text-gray-400 hover:text-gray-200 select-none">
            Detalle del grupo ({signal.items.length} aviso{signal.items.length !== 1 ? 's' : ''})
          </summary>
          {signal.message && (
            <div className="mt-1.5 text-[11px] text-gray-400">{signal.message}</div>
          )}
          <ul className="mt-1.5 space-y-1">
            {signal.items.slice(0, 50).map(item => (
              <li key={item.id} className="flex items-start gap-2 rounded bg-dark-700/40 px-2 py-1 text-[11px] text-gray-300">
                <span className={`mt-1 shrink-0 w-1.5 h-1.5 rounded-full ${
                  item.severity === 'critical' ? 'bg-red-400' : item.severity === 'warning' ? 'bg-amber-400' : 'bg-blue-400'
                }`} />
                <div className="min-w-0 flex-1">
                  <div className="flex items-center gap-2 flex-wrap">
                    <span className="font-medium text-gray-200 truncate">{item.entity_title || item.title}</span>
                    {item.entity_title && item.title && item.title !== item.entity_title && (
                      <span className="text-gray-400 truncate">{item.title}</span>
                    )}
                    <code className="text-[10px] text-gray-500">{item.alert_type}</code>
                    {item.entity_slug && <span className="text-[10px] text-gray-500">{item.entity_slug}</span>}
                    <span className="ml-auto text-[10px] text-gray-500 whitespace-nowrap">{fmtDate(item.created_at)}</span>
                  </div>
                  {item.message && <div className="text-[10px] text-gray-500">{item.message}</div>}
                </div>
              </li>
            ))}
          </ul>
          {signal.items.length > 50 && (
            <div className="mt-1 text-[10px] text-gray-500">
              … y {signal.items.length - 50} aviso{signal.items.length - 50 !== 1 ? 's' : ''} más
            </div>
          )}
        </details>
      )}
      <dl className="mt-1.5 grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-x-4 gap-y-1 text-[10px]">
        <SignalField label="Canal" value={signal.channel} />
        {signal.video && <SignalField label="Vídeo" value={signal.video} />}
        <SignalField label="Fuente" value={signal.source} />
        <SignalField label="Confianza" value={signal.confidence} />
        {isAggregated && firstSeen && (
          <SignalField label="Primera detección" value={fmtDate(firstSeen) || 'Sin timestamp'} />
        )}
        <SignalField
          label={isAggregated ? 'Última detección' : 'Detectado'}
          value={fmtDate(lastSeen) || 'Sin timestamp'}
        />
        <SignalField label="Alcance" value={signal.scope} />
        {signal.effect && signal.effect !== signal.summary && (
          <div className="sm:col-span-2"><SignalField label="Efecto" value={signal.effect} /></div>
        )}
      </dl>
    </article>
  )
}

function SignalField({ label, value }: { label: string; value: string }) {
  return (
    <div className="min-w-0">
      <dt className="uppercase tracking-[0.08em] text-gray-600">{label}</dt>
      <dd className="truncate text-gray-300" title={value}>{value}</dd>
    </div>
  )
}
