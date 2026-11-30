import type { TFunction } from 'i18next'

export const EXT_SLOT_KEYS = ['ext1', 'ext2'] as const

export function isExternalSlot(slotKey: string | null | undefined): boolean {
  if (!slotKey) return false
  const bare = slotKey.includes(':') ? slotKey.slice(slotKey.lastIndexOf(':') + 1) : slotKey
  return (EXT_SLOT_KEYS as readonly string[]).includes(bare)
}

/**
 * Human-readable label for a slot key.
 *   "ams1_tray2"          → "AMS 1 · T2"
 *   "ext1"                → "External spool"
 *   "ext2"                → "External spool 2 (left)"
 *   "My Printer:ams1_tray2" → "My Printer: AMS 1 · T2"
 * Unknown formats are returned unchanged.
 */
export function formatSlotLabel(slotKey: string, t: TFunction): string {
  const sep = slotKey.lastIndexOf(':')
  const prefix = sep >= 0 ? slotKey.slice(0, sep) : ''
  const bare = sep >= 0 ? slotKey.slice(sep + 1) : slotKey

  let label = bare
  const m = bare.match(/^ams(\d+)_tray(\d+)$/)
  if (m) label = t('slots.ams', { unit: m[1], tray: m[2] })
  else if (bare === 'ext1') label = t('slots.external')
  else if (bare === 'ext2') label = t('slots.external2')

  return prefix ? `${prefix}: ${label}` : label
}
