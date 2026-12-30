import { useState, useEffect, useCallback } from 'react'
import { Bell, BellOff, CheckCircle, Eye, XCircle } from 'lucide-react'
import { api, formatApiDate, type AlertGroup, type AlertGroupItem } from '../../lib/api'
import { isInformationalAlert } from '../../lib/alertCategories'
import type { MonitorUpdate } from '../../hooks/useMonitorWebSocket'

interface Alert {
  id: number
  entity_type: string
  entity_id: number | null
  channel_id: number | null
  alert_type: string
  severity: string
  title: string
  message: string
  acknowledged: boolean
  resolved: boolean
  created_at: string
  entity_title: string | null
  entity_slug: string | null
}

type SevFilter = 'todas' | 'critical' | 'warning' | 'info'

interface AlertGroupStats {
  total_groups: number
  problem_groups: number
  critical_groups: number
  warning_groups: number
  info_groups: number
  total_alerts: number
}

function isGroupInfo(g: AlertGroup): boolean {
  const cat = (g.category || '').toLowerCase()
  if (cat === 'info' || cat === 'informational' || cat === 'completed' || g.severity === 'info') return true
  if (g.items?.length) return g.items.every(i => isInformationalAlert(i.alert_type, i.severity))
  return false
}

interface AlertsPanelProps {
  /** Eventos del WebSocket único de la página Monitor (el padre es el dueño). */
  lastUpdate?: MonitorUpdate | null
}

export default function AlertsPanel({ lastUpdate }: AlertsPanelProps) {
  const [alerts, setAlerts] = useState<Alert[]>([])
  const [groups, setGroups] = useState<AlertGroup[]>([])
  const [groupStats, setGroupStats] = useState<AlertGroupStats | null>(null)
  // Total real de la API (respeta status). null si el backend no lo envía.
  const [total, setTotal] = useState<number | null>(null)
  const [filter, setFilter] = useState<'active' | 'all'>('active')
  const [sevFilter, setSevFilter] = useState<SevFilter>('todas')
  const [silenced, setSilenced] = useState<string[]>([])
  const [expandedGroupKey, setExpandedGroupKey] = useState<string | null>(null)
  const [expandedId, setExpandedId] = useState<number | null>(null)

  // Pestaña "Activas": una fila por CAUSA (grupo), nunca una por alerta cruda.
  const fetchGroups = useCallback(async () => {
    try {
      const res = await api.getMonitorAlertGroups('active')
      const list = res.groups || []
      setGroups(list)
      const problems = list.filter(g => !isGroupInfo(g))
      setGroupStats({
        total_groups: typeof res.total_groups === 'number' ? res.total_groups : list.length,
        problem_groups: typeof res.problem_groups === 'number' ? res.problem_groups : problems.length,
        critical_groups: typeof res.critical_groups === 'number'
          ? res.critical_groups
          : problems.filter(g => g.severity === 'critical').length,
        warning_groups: typeof res.warning_groups === 'number'
          ? res.warning_groups
          : problems.filter(g => g.severity === 'warning').length,
        info_groups: typeof res.info_groups === 'number' ? res.info_groups : list.filter(isGroupInfo).length,
        total_alerts: typeof res.total_alerts === 'number'
          ? res.total_alerts
          : list.reduce((n, g) => n + (g.count || 0), 0),
      })
    } catch { /* silent */ }
  }, [])

  // Pestaña "Todas" sigue usando la lista cruda de alertas.
  const fetchAlerts = useCallback(async () => {
    if (filter !== 'all') return
    try {
      const res = await api.getMonitorAlerts(undefined)
      setAlerts(res.alerts || [])
      setTotal(typeof res.total === 'number' ? res.total : null)
    } catch { /* silent */ }
  }, [filter])

  const fetchSilenced = useCallback(async () => {
    try {
      const res = await api.getSilencedAlertTypes()
      setSilenced(res.types || [])
    } catch { /* silent */ }
  }, [])

  const refresh = useCallback(async () => {
    await Promise.all([fetchGroups(), fetchAlerts()])
  }, [fetchGroups, fetchAlerts])

  useEffect(() => { fetchGroups() }, [fetchGroups])
  useEffect(() => { fetchAlerts() }, [fetchAlerts])
  useEffect(() => { fetchSilenced() }, [fetchSilenced])

  // Refresca la lista con el WebSocket del padre (sin abrir una conexión
  // propia). También al resolverse alertas: antes solo se refrescaba al crear.
  useEffect(() => {
    if (
      lastUpdate?.type === 'health_update'
      && ((lastUpdate.alerts_created || 0) > 0 || (lastUpdate.alerts_resolved || 0) > 0)
    ) {
      refresh()
    }
  }, [lastUpdate, refresh])

  const isInfo = (a: Alert | AlertGroupItem) => isInformationalAlert(a.alert_type, a.severity)

  // Pestaña "Activas": filas = GRUPOS (causas). Filtro de severidad/categoría
  // en cliente sobre los grupos activos.
  const visibleGroups = groups.filter(g => {
    if (sevFilter === 'info') return isGroupInfo(g)
    if (isGroupInfo(g)) return false
    if (sevFilter === 'todas') return true
    return g.severity === sevFilter
  })

  // Pestaña "Todas": lista cruda de alertas (comportamiento previo).
  const visibleAlerts = alerts.filter(a => {
    if (sevFilter === 'info') return isInfo(a)
    if (isInfo(a)) return false
    if (sevFilter === 'todas') return true
    return a.severity === sevFilter
  })

  // Contadores de pestañas SIEMPRE en GRUPOS activos (causas), nunca en filas.
  const groupProblems = groups.filter(g => !isGroupInfo(g))
  const problemCount = groupStats?.problem_groups ?? groupProblems.length
  const critical = groupStats?.critical_groups
    ?? groupProblems.filter(g => g.severity === 'critical').length
  const warning = groupStats?.warning_groups
    ?? groupProblems.filter(g => g.severity === 'warning').length
  const info = groupStats?.info_groups ?? groups.filter(isGroupInfo).length
  // "nuevas" = grupos con algún aviso sin reconocer ni resolver (no filas).
  const unacked = groupProblems.filter(g =>
    (g.items || []).some(item => !item.resolved && !item.acknowledged)
  ).length

  const MAX_VISIBLE = 50
  const shownAlerts = visibleAlerts.slice(0, MAX_VISIBLE)
  // Estado honesto para "Todas": si la API da total y la pestaña "Problemas"
  // coincide con el filtro del servidor, "X de total"; si no, "X de visible".
  const serverTotal = sevFilter === 'todas' ? total : null
  const totalForTab = serverTotal != null ? Math.max(serverTotal, visibleAlerts.length) : visibleAlerts.length
  const showCountNote = totalForTab > shownAlerts.length
  // Total honesto de causas (sin límite de filas): se muestra el total_groups.
  const totalGroups = groupStats?.total_groups ?? groups.length
  const totalAlertsInGroups = groupStats?.total_alerts
    ?? groups.reduce((n, g) => n + (g.count || 0), 0)

  async function handleAck(id: number) {
    await api.acknowledgeMonitorAlert(id)
    refresh()
  }

  async function handleResolve(id: number) {
    await api.resolveMonitorAlert(id)
    refresh()
  }

  async function handleResolveAll() {
    const scope = sevFilter === 'todas'
      ? 'TODAS las alertas activas (incluye informativas del servidor)'
      : `TODAS las alertas activas de severidad ${sevFilter}`
    if (!confirm(`¿Resolver ${scope}?`)) return
    // Respeta el filtro visible: antes resolvía también las alertas ocultas
    // por la pestaña de severidad, incluidas críticas no revisadas.
    await api.resolveAllMonitorAlerts(sevFilter === 'todas' ? undefined : sevFilter)
    refresh()
  }

  async function handleSilenceType(alertType: string, isSilenced: boolean) {
    await api.silenceAlertType(alertType, !isSilenced)
    await Promise.all([fetchSilenced(), refresh()])
  }

  function severityBadge(s: string) {
    const map: Record<string, string> = {
      critical: 'bg-red-500/20 text-red-400 border-red-500/30',
      warning: 'bg-amber-500/20 text-amber-400 border-amber-500/30',
      info: 'bg-blue-500/20 text-blue-400 border-blue-500/30',
    }
    return map[s] || 'bg-gray-500/20 text-gray-400 border-gray-500/30'
  }

  /** Highlight special alert types with distinctive colors */
  function alertTypeBadge(a: Alert | AlertGroupItem): string {
    if (isInfo(a)) {
      return 'bg-emerald-500/15 text-emerald-300 border-emerald-500/25'
    }
    if (a.alert_type === 'view_gap_detected') {
      return 'bg-orange-500/20 text-orange-400 border-orange-500/30'
    }
    if (a.alert_type.startsWith('platform_token_expired') || a.alert_type === 'llm_credit_exhausted') {
      return 'bg-red-600/20 text-red-400 border-red-500/40'
    }
    if (a.alert_type === 'llm_credit_low') {
      return 'bg-amber-500/20 text-amber-400 border-amber-500/30'
    }
    if (a.alert_type === 'task_stalled') {
      return 'bg-red-600/20 text-red-300 border-red-500/40'
    }
    if (a.alert_type === 'yt_token_invalid' || a.alert_type === 'yt_upload_error') {
      return 'bg-rose-600/20 text-rose-300 border-rose-500/40'
    }
    if (a.alert_type === 'phase_nonfatal') {
      return 'bg-sky-500/20 text-sky-300 border-sky-500/30'
    }
    return severityBadge(a.severity)
  }

  function alertTypeIcon(a: Alert | AlertGroupItem): string {
    if (a.alert_type === 'view_gap_detected') return 'view_gap'
    if (a.alert_type.startsWith('platform_token_expired')) return 'token_expired'
    if (a.alert_type === 'llm_credit_exhausted') return 'credit_exhausted'
    if (a.alert_type === 'llm_credit_low') return 'credit_low'
    return a.alert_type
  }

  function fmtTime(iso: string) {
    try {
      return formatApiDate(iso, { hour: '2-digit', minute: '2-digit', day: '2-digit', month: '2-digit' }) || iso
    } catch { return iso }
  }

  function groupBadge(g: AlertGroup): string {
    if (isGroupInfo(g)) return 'bg-emerald-500/15 text-emerald-300 border-emerald-500/25'
    const first = g.items?.[0]
    if (first) return alertTypeBadge(first)
    return severityBadge(g.severity)
  }

  const sevTabs: { key: SevFilter; label: string; count: number; cls: string }[] = [
    { key: 'todas', label: 'Problemas', count: problemCount, cls: 'text-gray-400' },
    { key: 'critical', label: 'Críticas', count: critical, cls: 'text-red-400' },
    { key: 'warning', label: 'Avisos', count: warning, cls: 'text-amber-400' },
    { key: 'info', label: 'Info', count: info, cls: 'text-emerald-400' },
  ]

  return (
    <div className="glass rounded-xl p-5 border border-surface-border">
      {/* Header */}
      <div className="flex items-center justify-between mb-3">
        <h3 className="text-sm font-semibold text-gray-300 flex items-center gap-2">
          <Bell size={14} className={critical > 0 ? 'text-red-400 animate-pulse' : 'text-gray-500'} />
          Alertas
          {(unacked > 0 || problemCount > 0) && (
            <span className={`text-[10px] px-1.5 py-0.5 rounded-full font-medium ${
              unacked > 0 ? 'bg-red-500/20 text-red-400' : 'bg-gray-500/20 text-gray-500'
            }`}>
              {unacked > 0 ? `${unacked} nuevas` : problemCount}
            </span>
          )}
        </h3>
        <div className="flex gap-1">
          {(['active', 'all'] as const).map(f => (
            <button
              key={f}
              onClick={() => setFilter(f)}
              className={`px-2 py-0.5 rounded text-[10px] font-medium transition-colors ${
                filter === f
                  ? 'bg-neon-red/10 text-neon-red border border-neon-red/20'
                  : 'text-gray-500 hover:text-gray-300'
              }`}
            >
              {f === 'active' ? 'Activas' : 'Todas'}
            </button>
          ))}
          {unacked > 0 && (
            <button
              onClick={handleResolveAll}
              className="px-2 py-0.5 rounded text-[10px] font-medium text-emerald-400 hover:bg-emerald-500/10 border border-emerald-500/20 transition-colors"
              title="Resolver todas las alertas activas"
            >
              ✓ Todas
            </button>
          )}
        </div>
      </div>

      {/* Severity tabs */}
      <div className="flex gap-1.5 mb-3">
        {sevTabs.map(t => (
          <button
            key={t.key}
            onClick={() => setSevFilter(t.key)}
            className={`px-2 py-0.5 rounded text-[10px] font-medium transition-colors border ${
              sevFilter === t.key
                ? 'bg-gray-600/30 border-gray-500/40 text-gray-200'
                : 'border-transparent hover:bg-gray-600/20 text-gray-500'
            }`}
          >
            <span className={t.cls}>{t.label}</span>
            <span className="ml-1 text-gray-500">{t.count}</span>
          </button>
        ))}
      </div>

      {/* Silenced types chips */}
      {silenced.length > 0 && (
        <div className="flex flex-wrap gap-1 mb-3">
          {silenced.map(st => (
            <span
              key={st}
              className="inline-flex items-center gap-1 text-[9px] px-1.5 py-0.5 rounded bg-gray-500/10 text-gray-500 border border-gray-500/20"
              title="Tipo silenciado — clic para reactivar"
            >
              <BellOff size={9} />
              {st}
              <button
                onClick={() => handleSilenceType(st, true)}
                className="text-gray-400 hover:text-gray-200"
              >
                ×
              </button>
            </span>
          ))}
        </div>
      )}

      {/* Lista: una fila por GRUPO (causa) en "Activas"; alertas crudas en "Todas" */}
      {filter === 'active' ? (
        visibleGroups.length === 0 ? (
          <div className="text-center py-8">
            <CheckCircle size={28} className="mx-auto mb-2 text-emerald-600" />
            <p className="text-gray-500 text-xs">
              {sevFilter === 'info' ? 'Sin informativos' : 'Sin alertas activas'}
            </p>
          </div>
        ) : (
          <>
            <p className="mb-1.5 text-[10px] text-gray-500">
              {visibleGroups.length < totalGroups
                ? `Mostrando ${visibleGroups.length} de ${totalGroups} causas`
                : `${totalGroups} causa${totalGroups !== 1 ? 's' : ''}`}
              {' · '}{totalAlertsInGroups} aviso{totalAlertsInGroups !== 1 ? 's' : ''}
            </p>
            <div className="space-y-1 max-h-[500px] overflow-y-auto">
              {visibleGroups.map(g => {
                const isOpen = expandedGroupKey === g.key
                const items = g.items || []
                return (
                  <div
                    key={g.key}
                    className="text-xs rounded-lg border border-surface-border/40 transition-colors hover:bg-dark-600/30"
                  >
                    {/* Fila del grupo (causa) */}
                    <div className="flex items-center gap-2 px-2.5 py-1.5">
                      <span className={`shrink-0 w-1 h-1 rounded-full ${
                        g.severity === 'critical' ? 'bg-red-400' : g.severity === 'warning' ? 'bg-amber-400' : 'bg-blue-400'
                      }`} />
                      <span className={`shrink-0 text-[10px] px-1 rounded font-medium border ${groupBadge(g)}`}>
                        {isGroupInfo(g) ? 'info' : (items[0] ? alertTypeIcon(items[0]) : (g.severity || 'alerta'))}
                      </span>
                      <button
                        className="text-gray-200 font-medium truncate text-left flex-1 hover:underline"
                        onClick={() => setExpandedGroupKey(isOpen ? null : g.key)}
                        aria-expanded={isOpen}
                      >
                        {g.label}
                      </button>
                      <span className="shrink-0 text-[10px] px-1.5 py-0.5 rounded bg-dark-700 text-gray-300 whitespace-nowrap">
                        ×{g.count} aviso{g.count !== 1 ? 's' : ''}
                      </span>
                      <span className="shrink-0 text-[10px] text-gray-500 whitespace-nowrap">
                        {g.entity_count} entidad{g.entity_count !== 1 ? 'es' : ''}
                      </span>
                      <span className="text-gray-600 shrink-0">{fmtTime(g.latest_at)}</span>
                    </div>
                    {/* Detalle del grupo: filas individuales SOLO dentro del grupo */}
                    {isOpen && (
                      <div className="px-2.5 pb-2 pt-1.5 border-t border-surface-border/20 space-y-1">
                        {g.message && (
                          <div className="text-[10px] text-gray-500">{g.message}</div>
                        )}
                        {items.map(a => {
                          const itemTitle = a.entity_title && a.entity_title !== a.title
                            ? `${a.entity_title} — ${a.title}`
                            : a.title
                          return (
                            <div
                              key={a.id}
                              className={`rounded border border-surface-border/20 bg-dark-900/30 ${a.resolved ? 'opacity-50' : ''}`}
                            >
                              <div className="flex items-center gap-2 px-2 py-1">
                                <span className={`shrink-0 w-1 h-1 rounded-full ${
                                  a.severity === 'critical' ? 'bg-red-400' : a.severity === 'warning' ? 'bg-amber-400' : 'bg-blue-400'
                                }`} />
                                <span className={`shrink-0 text-[10px] px-1 rounded font-medium border ${alertTypeBadge(a)}`}>
                                  {alertTypeIcon(a)}
                                </span>
                                <button
                                  className="text-gray-300 font-medium truncate text-left flex-1 hover:underline"
                                  onClick={() => setExpandedId(expandedId === a.id ? null : a.id)}
                                >
                                  {itemTitle}
                                </button>
                                <span className="text-gray-600 shrink-0">{fmtTime(a.created_at)}</span>
                                <button
                                  onClick={() => handleSilenceType(a.alert_type, false)}
                                  className="shrink-0 p-0.5 text-gray-600 hover:text-gray-300 rounded"
                                  title={`Silenciar tipo '${a.alert_type}' (ocultar del panel)`}
                                >
                                  <BellOff size={11} />
                                </button>
                                {!a.resolved && !a.acknowledged && (
                                  <button
                                    onClick={() => handleAck(a.id)}
                                    className="shrink-0 p-0.5 text-amber-400 hover:bg-amber-500/10 rounded"
                                    title="Visto"
                                  >
                                    <Eye size={11} />
                                  </button>
                                )}
                                {!a.resolved && (
                                  <button
                                    onClick={() => handleResolve(a.id)}
                                    className="shrink-0 p-0.5 text-emerald-400 hover:bg-emerald-500/10 rounded"
                                    title="Resolver"
                                  >
                                    <CheckCircle size={11} />
                                  </button>
                                )}
                              </div>
                              {expandedId === a.id && a.message && (
                                <div className="px-3 pb-1.5 text-[10px] text-gray-500 border-t border-surface-border/20 pt-1.5">
                                  {a.message}
                                  {a.entity_title && (
                                    <span className="ml-2 text-gray-600">
                                      [{a.entity_type}: {a.entity_title}]
                                    </span>
                                  )}
                                </div>
                              )}
                            </div>
                          )
                        })}
                        {items.length === 0 && !g.message && (
                          <div className="text-[10px] text-gray-500">Sin detalle de avisos.</div>
                        )}
                      </div>
                    )}
                  </div>
                )
              })}
            </div>
          </>
        )
      ) : visibleAlerts.length === 0 ? (
        <div className="text-center py-8">
          <CheckCircle size={28} className="mx-auto mb-2 text-emerald-600" />
          <p className="text-gray-500 text-xs">
            {sevFilter === 'info' ? 'Sin informativos' : 'Sin alertas'}
          </p>
        </div>
      ) : (
        <>
        {showCountNote && (
          <p className="mb-1.5 text-[10px] text-gray-500">
            Mostrando {shownAlerts.length} de {totalForTab}
            {sevFilter === 'todas' && serverTotal == null ? ' (lista filtrada)' : ''}
          </p>
        )}
        <div className="space-y-1 max-h-[500px] overflow-y-auto">
          {shownAlerts.map(a => (
            <div
              key={a.id}
              className={`text-xs rounded-lg border transition-colors ${
                a.resolved ? 'opacity-50' : ''
              } hover:bg-dark-600/30`}
            >
              {/* Compact row */}
              <div className="flex items-center gap-2 px-2.5 py-1.5">
                <span className={`shrink-0 w-1 h-1 rounded-full ${
                  a.severity === 'critical' ? 'bg-red-400' : a.severity === 'warning' ? 'bg-amber-400' : 'bg-blue-400'
                }`} />
                <span className={`shrink-0 text-[10px] px-1 rounded font-medium border ${alertTypeBadge(a)}`}>
                  {alertTypeIcon(a)}
                </span>
                <button
                  className="text-gray-300 font-medium truncate text-left flex-1 hover:underline"
                  onClick={() => setExpandedId(expandedId === a.id ? null : a.id)}
                >
                  {a.title}
                </button>
                <span className="text-gray-600 shrink-0">{fmtTime(a.created_at)}</span>
                <button
                  onClick={(e) => { e.stopPropagation(); handleSilenceType(a.alert_type, false) }}
                  className="shrink-0 p-0.5 text-gray-600 hover:text-gray-300 rounded"
                  title={`Silenciar tipo '${a.alert_type}' (ocultar del panel)`}
                >
                  <BellOff size={11} />
                </button>
                {!a.resolved && !a.acknowledged && (
                  <button
                    onClick={(e) => { e.stopPropagation(); handleAck(a.id) }}
                    className="shrink-0 p-0.5 text-amber-400 hover:bg-amber-500/10 rounded"
                    title="Visto"
                  >
                    <Eye size={11} />
                  </button>
                )}
                {!a.resolved && (
                  <button
                    onClick={(e) => { e.stopPropagation(); handleResolve(a.id) }}
                    className="shrink-0 p-0.5 text-emerald-400 hover:bg-emerald-500/10 rounded"
                    title="Resolver"
                  >
                    <CheckCircle size={11} />
                  </button>
                )}
              </div>
              {/* Expanded detail */}
              {expandedId === a.id && a.message && (
                <div className="px-3 pb-2 text-[10px] text-gray-500 border-t border-surface-border/20 pt-1.5">
                  {a.message}
                  {a.entity_title && (
                    <span className="ml-2 text-gray-600">
                      [{a.entity_type}: {a.entity_title}]
                    </span>
                  )}
                </div>
              )}
            </div>
          ))}
        </div>
        </>
      )}
    </div>
  )
}
