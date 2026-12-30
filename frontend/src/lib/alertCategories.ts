// Categorización compartida de alertas del monitor.
// Fuente única para el centro superior (AlertCenter) y el panel (AlertsPanel):
// una alerta técnica o un aviso de "completado" NUNCA debe presentarse como
// enforcement interno ni contar como incidencia activa.

export type AlertCategory = 'strike' | 'removal' | 'internal' | 'technical' | 'info'

// Tipos que son confirmación de éxito / estado informativo (equivalente front
// de INFO_ALERT_RETENTION_TYPES en api/services/lifecycle_monitor.py).
const INFO_ALERT_TYPES = new Set([
  'editorial_review_success',
  'ia_mark_health_ok',
  'ia_backfill_complete',
  'ia_backfill_channel_done',
  'improvement_deployed',
])

const INFO_ALERT_PREFIXES = ['recovery_checkpoint_']

// Enforcement real de YouTube (strike / retirada). Nada más es enforcement.
const STRIKE_ALERT_TYPES = new Set(['spam_strike'])
const REMOVAL_ALERT_TYPES = new Set(['silent_removal', 'channel_delivery_unavailable'])
// Política interna real (no un error genérico): reducción de frecuencia por spam.
const INTERNAL_ENFORCEMENT_TYPES = new Set(['spam_frequency_reduced'])

export function isInformationalAlert(alertType: string, severity?: string | null): boolean {
  const t = (alertType || '').toLowerCase()
  if (INFO_ALERT_TYPES.has(t)) return true
  if (INFO_ALERT_PREFIXES.some(prefix => t.startsWith(prefix))) return true
  if (t.startsWith('ia_backfill_') && t.endsWith('_done')) return true
  return severity === 'info'
}

export function classifyAlert(input: {
  alert_type: string
  severity?: string | null
  classification?: string | null
}): AlertCategory {
  const t = (input.alert_type || '').toLowerCase()
  if (REMOVAL_ALERT_TYPES.has(t)) return 'removal'
  if (STRIKE_ALERT_TYPES.has(t) || input.classification === 'confirmed_strike') return 'strike'
  if (INTERNAL_ENFORCEMENT_TYPES.has(t)) return 'internal'
  if (isInformationalAlert(t, input.severity)) return 'info'
  return 'technical'
}

export const SIGNAL_LABELS: Record<AlertCategory | 'global', string> = {
  strike: 'Strike confirmado',
  removal: 'Retirada no confirmada',
  internal: 'Enforcement interno',
  technical: 'Error técnico',
  info: 'Información',
  global: 'Riesgo global',
}
