import { useState } from 'react'
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import { useTranslation } from 'react-i18next'
import { api } from '../api'
import type { DashboardStats, PrintJob, PrinterConfig, PrinterStatus, AMSTray, Spool, PrinterEnergy } from '../types'
import { AlertTriangle, Printer, Zap, CheckCircle2 } from 'lucide-react'
import { findBestSpoolMatch } from '../utils/amsMatch'
import { formatSlotLabel } from '../utils/slots'
import { formatDistanceToNow } from 'date-fns'
import { enUS, de, es, type Locale } from 'date-fns/locale'
import { useHATZ, useCurrencyFormatter, useCurrencySymbol } from '../hooks/useHATZ'
import { parseUTC } from '../utils/time'
import {
  BarChart, Bar, XAxis, YAxis, Tooltip, ResponsiveContainer, Cell,
  PieChart, Pie, Legend, CartesianGrid,
} from 'recharts'

const LOCALE_MAP: Record<string, Locale> = { en: enUS, de, es }

const PIE_COLORS = [
  '#3b82f6', '#10b981', '#f59e0b', '#ef4444', '#8b5cf6',
  '#06b6d4', '#f97316', '#84cc16', '#ec4899', '#6366f1',
]

const TT_STYLE = { background: '#1c1c1e', border: '1px solid #48484a', borderRadius: 8, color: '#f5f5f7' }
const TT_LABEL = { color: '#d1d5db' }
const TT_ITEM  = { color: '#f5f5f7' }

// ── Combined inventory card ───────────────────────────────────────────────────

function InventoryCard({ stats }: { stats: DashboardStats }) {
  const { t } = useTranslation()
  const fmtCurrency = useCurrencyFormatter()

  const rows = [
    {
      label:  t('dashboard.totalPurchased'),
      spools: stats.total_spools,
      kg:     stats.total_filament_kg,
      eur:    stats.total_filament_spent_eur,
      dim:    false,
    },
    {
      label:  t('dashboard.printedSpent'),
      spools: stats.empty_spools,
      kg:     stats.total_filament_kg - stats.total_available_kg,
      eur:    stats.total_filament_spent_eur - stats.total_available_eur,
      dim:    true,
    },
    {
      label:  t('dashboard.available'),
      spools: stats.active_spools,
      kg:     stats.total_available_kg,
      eur:    stats.total_available_eur,
      est:    true,
      dim:    false,
    },
    ...(stats.refill_pack_spools > 0 ? [{
      label:  t('dashboard.refillPacks'),
      spools: stats.refill_pack_spools,
      kg:     stats.refill_pack_kg,
      eur:    stats.refill_pack_spent_eur,
      dim:    true,
    }] : []),
  ]

  return (
    <div className="card">
      <p className="text-xs font-semibold text-gray-400 uppercase tracking-wider mb-3">
        {t('dashboard.inventoryGroup')}
      </p>
      <table className="w-full">
        <thead>
          <tr className="border-b border-surface-3">
            <th className="pb-2 text-left" />
            <th className="pb-2 text-right text-xs font-medium text-gray-500 pl-5 whitespace-nowrap">
              {t('dashboard.spoolsGroup')}
            </th>
            <th className="pb-2 text-right text-xs font-medium text-gray-500 pl-5 whitespace-nowrap">
              {t('dashboard.colWeight')}
            </th>
            <th className="pb-2 text-right text-xs font-medium text-gray-500 pl-5 whitespace-nowrap">
              {t('dashboard.colMoney')}
            </th>
          </tr>
        </thead>
        <tbody>
          {rows.map(r => (
            <tr key={r.label} className="border-b border-surface-3/40 last:border-0">
              <td className={`py-2.5 pr-4 text-sm ${r.dim ? 'text-gray-500' : 'text-gray-300'}`}>{r.label}</td>
              <td className={`py-2.5 pl-5 text-right text-sm font-semibold tabular-nums ${r.dim ? 'text-gray-500' : 'text-white'}`}>
                {r.spools}
              </td>
              <td className={`py-2.5 pl-5 text-right text-sm font-semibold tabular-nums whitespace-nowrap ${r.dim ? 'text-gray-500' : 'text-white'}`}>
                {r.kg.toFixed(2)} kg
              </td>
              <td className={`py-2.5 pl-5 text-right text-sm tabular-nums whitespace-nowrap ${r.dim ? 'text-gray-500' : 'text-gray-300'}`}>
                {fmtCurrency(r.eur)}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

// ── Running job card ──────────────────────────────────────────────────────────

const LIVE_UNITS: Record<string, string> = {
  print_progress: '%',
  remaining_time: ' min',
  print_weight:   'g',
}
const LIVE_KEYS = ['print_stage', 'print_progress', 'remaining_time', 'print_weight', 'ams_active', 'active_tray'] as const

function RunningJobCard({ job, printers }: { job: PrintJob; printers: PrinterConfig[] }) {
  const { t, i18n } = useTranslation()
  const liveLabels: Record<string, string> = {
    print_stage:    t('settings.bambuCloud.statusStage'),
    print_progress: t('settings.bambuCloud.statusProgress'),
    remaining_time: t('settings.bambuCloud.statusRemaining'),
    print_weight:   'Weight',
    ams_active:     'AMS',
    active_tray:    t('settings.bambuCloud.statusActiveTray'),
  }
  const locale = LOCALE_MAP[i18n.resolvedLanguage ?? 'en'] ?? enUS
  const tz = useHATZ()
  const qc = useQueryClient()

  const printer = printers.find(p => p.name === job.printer_name) ?? null

  const { data: status } = useQuery<PrinterStatus>({
    queryKey: ['printer-status-live', printer?.id],
    queryFn: () => api.getPrinterStatus(printer!.id),
    enabled: !!printer,
    refetchInterval: 10_000,
  })

  const forceFinishMut = useMutation({
    mutationFn: () => api.updatePrint(job.id, {
      finished_at: new Date().toISOString(),
      success: true,
    }),
    onSuccess: () => qc.invalidateQueries({ queryKey: ['dashboard'] }),
  })

  const handleForceFinish = () => {
    if (!window.confirm(t('dashboard.forceFinishConfirm'))) return
    forceFinishMut.mutate()
  }

  const liveEntries = status
    ? LIVE_KEYS.map(k => [k, status[k]] as [string, string | null]).filter(([, v]) => v != null && v !== '')
    : []

  return (
    <div className="card border border-blue-800/60 bg-blue-950/20">
      <div className="flex items-start justify-between gap-3">
        <div className="flex items-center gap-2 min-w-0">
          <Zap size={15} className="text-blue-400 shrink-0 mt-0.5" />
          <div className="min-w-0">
            <p className="text-sm font-semibold text-white truncate">{job.name}</p>
            <p className="text-xs text-gray-500 mt-0.5">
              {job.printer_name && <span>{job.printer_name} · </span>}
              {t('dashboard.runningFor')} {formatDistanceToNow(parseUTC(job.started_at), { locale })}
            </p>
          </div>
        </div>
        <div className="flex items-center gap-2 shrink-0">
          <button
            className="flex items-center gap-1 text-xs text-gray-400 hover:text-white border border-surface-3 hover:border-gray-500 rounded px-2 py-0.5 transition-colors disabled:opacity-50"
            onClick={handleForceFinish}
            disabled={forceFinishMut.isPending}
            title={t('dashboard.forceFinish')}
          >
            <CheckCircle2 size={12} />
            {t('dashboard.forceFinish')}
          </button>
          <span className="text-xs bg-blue-900 text-blue-300 px-2 py-0.5 rounded-full">
            {t('dashboard.runningJob')}
          </span>
        </div>
      </div>

      {liveEntries.length > 0 && (
        <div className="mt-3 pt-3 border-t border-blue-800/40 flex flex-wrap gap-x-5 gap-y-1">
          {liveEntries.map(([key, val]) => (
            <span key={key} className="text-xs text-gray-500">
              {liveLabels[key]}: <span className="text-gray-200 font-medium">{val}{LIVE_UNITS[key] ?? ''}</span>
            </span>
          ))}
        </div>
      )}
    </div>
  )
}

// ── Recent print row ──────────────────────────────────────────────────────────

function PrintRow({ job }: { job: PrintJob }) {
  const { i18n } = useTranslation()
  const fmtCurrency = useCurrencyFormatter()
  const locale = LOCALE_MAP[i18n.resolvedLanguage ?? 'en'] ?? enUS
  return (
    <div className="flex items-center justify-between py-2.5 border-b border-surface-3 last:border-0">
      <div className="min-w-0">
        <p className="text-sm font-medium text-white truncate">{job.name}</p>
        <p className="text-xs text-gray-500">
          {formatDistanceToNow(parseUTC(job.started_at), { addSuffix: true, locale })}
          {job.printer_name && ` · ${job.printer_name}`}
        </p>
      </div>
      <div className="text-right shrink-0 ml-4">
        <p className="text-sm text-white">{(job.total_grams / 1000).toFixed(3)} kg</p>
        {job.total_cost > 0 && (
          <p className="text-xs text-gray-400">{fmtCurrency(job.total_cost)}</p>
        )}
      </div>
    </div>
  )
}

// ── Chart section ─────────────────────────────────────────────────────────────

type ChartTab = 'materials' | 'cost' | 'weight' | 'location' | 'timeline' | 'energy'

function ChartSection({ stats }: { stats: DashboardStats }) {
  const { t } = useTranslation()
  const fmtCurrency = useCurrencyFormatter()
  const currencySymbol = useCurrencySymbol()
  const [tab, setTab] = useState<ChartTab>('materials')

  const hasEnergy = stats.printer_energy.length > 0

  const TAB_LABELS: { key: ChartTab; label: string }[] = [
    { key: 'materials', label: t('dashboard.tabs.materials') },
    { key: 'cost',      label: t('dashboard.tabs.cost') },
    { key: 'weight',    label: t('dashboard.tabs.weight') },
    { key: 'location',  label: t('dashboard.tabs.location') },
    { key: 'timeline',  label: t('dashboard.tabs.timeline') },
    ...(hasEnergy ? [{ key: 'energy' as ChartTab, label: t('dashboard.tabs.energy') }] : []),
  ]

  const pieData = stats.material_breakdown.map((m, i) => ({
    name: m.material,
    value: m.count,
    kg: m.current_kg,
    color: PIE_COLORS[i % PIE_COLORS.length],
  }))

  const costData = [
    { name: t('dashboard.chart.purchased'), value: stats.total_filament_spent_eur },
    { name: t('dashboard.chart.printed'),   value: +(stats.total_filament_spent_eur - stats.total_available_eur).toFixed(2) },
    { name: t('dashboard.chart.available'), value: stats.total_available_eur },
  ]

  const weightData = [
    { name: t('dashboard.chart.purchased'), value: stats.total_filament_kg },
    { name: t('dashboard.chart.printed'),   value: +(stats.total_filament_kg - stats.total_available_kg).toFixed(3) },
    { name: t('dashboard.chart.available'), value: stats.total_available_kg },
  ]

  const locationData = stats.price_by_location.map((l, i) => ({
    name: l.location,
    avg: l.avg_price,
    count: l.count,
    color: PIE_COLORS[i % PIE_COLORS.length],
  }))

  return (
    <div className="card">
      <div className="flex gap-1 mb-4 border-b border-surface-3 pb-3 flex-wrap">
        {TAB_LABELS.map(t => (
          <button
            key={t.key}
            onClick={() => setTab(t.key)}
            className={`px-3 py-1 text-xs rounded-lg transition-colors ${
              tab === t.key
                ? 'bg-accent text-white'
                : 'text-gray-400 hover:text-white hover:bg-surface-3'
            }`}
          >
            {t.label}
          </button>
        ))}
      </div>

      {tab === 'materials' && (
        pieData.length === 0
          ? <p className="text-sm text-gray-500">{t('dashboard.noSpools')}</p>
          : <ResponsiveContainer width="100%" height={260}>
              <PieChart>
                <Pie
                  data={pieData}
                  dataKey="value"
                  nameKey="name"
                  cx="50%"
                  cy="50%"
                  outerRadius={90}
                >
                  {pieData.map((entry, i) => <Cell key={i} fill={entry.color} />)}
                </Pie>
                <Tooltip
                  contentStyle={TT_STYLE}
                  labelStyle={TT_LABEL}
                  itemStyle={TT_ITEM}
                  formatter={(value: number, name: string, props) => [
                    `${value} ${value === 1 ? t('dashboard.chart.spool') : t('dashboard.chart.spools')} · ${props.payload.kg.toFixed(2)} kg`, name,
                  ]}
                />
                <Legend formatter={(v, entry: any) => (
                  <span style={{ color: '#9ca3af', fontSize: 12 }}>
                    {v}{entry?.payload?.value != null ? ` (${entry.payload.value})` : ''}
                  </span>
                )} />
              </PieChart>
            </ResponsiveContainer>
      )}

      {tab === 'cost' && (
        stats.total_filament_spent_eur === 0
          ? <p className="text-sm text-gray-500">{t('dashboard.noPurchaseData')}</p>
          : <ResponsiveContainer width="100%" height={240}>
              <BarChart data={costData} barSize={48}>
                <XAxis dataKey="name" tick={{ fill: '#9ca3af', fontSize: 12 }} axisLine={false} tickLine={false} />
                <YAxis tick={{ fill: '#9ca3af', fontSize: 11 }} axisLine={false} tickLine={false} />
                <Tooltip contentStyle={TT_STYLE} labelStyle={TT_LABEL} itemStyle={TT_ITEM} separator="" formatter={(v: number) => [fmtCurrency(v), '']} />
                <Bar dataKey="value" radius={[4, 4, 0, 0]}>
                  <Cell fill="#3b82f6" />
                  <Cell fill="#ef4444" />
                  <Cell fill="#10b981" />
                </Bar>
              </BarChart>
            </ResponsiveContainer>
      )}

      {tab === 'weight' && (
        stats.total_filament_kg === 0
          ? <p className="text-sm text-gray-500">{t('dashboard.noFilamentData')}</p>
          : <ResponsiveContainer width="100%" height={240}>
              <BarChart data={weightData} barSize={48}>
                <XAxis dataKey="name" tick={{ fill: '#9ca3af', fontSize: 12 }} axisLine={false} tickLine={false} />
                <YAxis tick={{ fill: '#9ca3af', fontSize: 11 }} axisLine={false} tickLine={false} />
                <Tooltip contentStyle={TT_STYLE} labelStyle={TT_LABEL} itemStyle={TT_ITEM} separator="" formatter={(v: number) => [`${v.toFixed(3)} kg`, '']} />
                <Bar dataKey="value" radius={[4, 4, 0, 0]}>
                  <Cell fill="#3b82f6" />
                  <Cell fill="#ef4444" />
                  <Cell fill="#10b981" />
                </Bar>
              </BarChart>
            </ResponsiveContainer>
      )}

      {tab === 'location' && (
        locationData.length === 0
          ? <p className="text-sm text-gray-500">{t('dashboard.noLocationData')}</p>
          : <ResponsiveContainer width="100%" height={240}>
              <BarChart data={locationData} barSize={40}>
                <XAxis dataKey="name" tick={{ fill: '#9ca3af', fontSize: 12 }} axisLine={false} tickLine={false} />
                <YAxis tick={{ fill: '#9ca3af', fontSize: 11 }} axisLine={false} tickLine={false} unit={currencySymbol} />
                <Tooltip
                  contentStyle={TT_STYLE}
                  labelStyle={TT_LABEL}
                  itemStyle={TT_ITEM}
                  formatter={(v: number, _: string, props) => [
                    `${fmtCurrency(v)} avg (${props.payload.count} ${props.payload.count !== 1 ? t('dashboard.chart.spools') : t('dashboard.chart.spool')})`,
                    t('dashboard.chart.avgPrice'),
                  ]}
                />
                <Bar dataKey="avg" radius={[4, 4, 0, 0]}>
                  {locationData.map((entry, i) => <Cell key={i} fill={entry.color} />)}
                </Bar>
              </BarChart>
            </ResponsiveContainer>
      )}

      {tab === 'timeline' && (
        stats.prints_per_day.length === 0
          ? <p className="text-sm text-gray-500">{t('dashboard.noPrints')}</p>
          : (() => {
              const data = stats.prints_per_day
              const total = data.length
              const minGap = Math.max(1, Math.floor(total / 24))
              let lastMonth = ''
              const tickFormatter = (dateStr: string, index: number) => {
                if (index % minGap !== 0) return ''
                const month = dateStr.slice(0, 7)
                if (month === lastMonth) return ''
                lastMonth = month
                const d = new Date(dateStr + 'T12:00:00Z')
                return d.toLocaleDateString(undefined, { month: 'short', year: '2-digit' })
              }
              return (
                <ResponsiveContainer width="100%" height={240}>
                  <BarChart data={data} barSize={total > 180 ? 2 : total > 60 ? 4 : 8} barCategoryGap={1}>
                    <CartesianGrid vertical={false} stroke="#2c2c2e" />
                    <XAxis
                      dataKey="date"
                      tick={{ fill: '#9ca3af', fontSize: 11 }}
                      axisLine={false}
                      tickLine={false}
                      tickFormatter={tickFormatter}
                      interval={0}
                    />
                    <YAxis
                      tick={{ fill: '#9ca3af', fontSize: 11 }}
                      axisLine={false}
                      tickLine={false}
                      allowDecimals={false}
                      width={24}
                    />
                    <Tooltip
                      contentStyle={TT_STYLE}
                      labelStyle={TT_LABEL}
                      itemStyle={TT_ITEM}
                      labelFormatter={(label: string) =>
                        new Date(label + 'T12:00:00Z').toLocaleDateString(undefined, {
                          weekday: 'short', day: 'numeric', month: 'short', year: 'numeric',
                        })
                      }
                      formatter={(v: number) => [v === 1 ? '1 print' : `${v} prints`, '']}
                      separator=""
                    />
                    <Bar dataKey="count" radius={[2, 2, 0, 0]}>
                      {data.map((entry, i) => (
                        <Cell key={i} fill={entry.count === 0 ? '#1e293b' : '#3b82f6'} />
                      ))}
                    </Bar>
                  </BarChart>
                </ResponsiveContainer>
              )
            })()
      )}

      {tab === 'energy' && (
        (() => {
          const energyData: (PrinterEnergy & { color: string })[] = stats.printer_energy.map((e, i) => ({
            ...e,
            color: PIE_COLORS[i % PIE_COLORS.length],
          }))
          const hasCost = energyData.some(e => e.energy_cost != null)
          return (
            <ResponsiveContainer width="100%" height={240}>
              <BarChart data={energyData} barSize={hasCost ? 20 : 40}>
                <XAxis dataKey="printer" tick={{ fill: '#9ca3af', fontSize: 12 }} axisLine={false} tickLine={false} />
                <YAxis tick={{ fill: '#9ca3af', fontSize: 11 }} axisLine={false} tickLine={false} />
                <Tooltip
                  contentStyle={TT_STYLE}
                  labelStyle={TT_LABEL}
                  itemStyle={TT_ITEM}
                  formatter={(v: number, name: string) =>
                    name === 'energy_kwh' ? [`${v.toFixed(3)} kWh`, t('dashboard.chart.energyKwh')] : [fmtCurrency(v), t('dashboard.chart.energyCost')]
                  }
                />
                <Bar dataKey="energy_kwh" radius={[4, 4, 0, 0]} name="energy_kwh">
                  {energyData.map((e, i) => <Cell key={i} fill={e.color} />)}
                </Bar>
                {hasCost && (
                  <Bar dataKey="energy_cost" radius={[4, 4, 0, 0]} name="energy_cost">
                    {energyData.map((e, i) => <Cell key={i} fill={e.color} fillOpacity={0.45} />)}
                  </Bar>
                )}
              </BarChart>
            </ResponsiveContainer>
          )
        })()
      )}

    </div>
  )
}

// ── AMS mismatch alert ────────────────────────────────────────────────────────

function AMSPrinterAlert({ printer, spools }: { printer: PrinterConfig; spools: Spool[] }) {
  const { t } = useTranslation()

  const { data: trays = [] } = useQuery<AMSTray[]>({
    queryKey: ['printer-ams', printer.id],
    queryFn: () => api.getPrinterAMS(printer.id),
    refetchInterval: 30_000,
  })

  const mismatches = trays.filter(tr =>
    tr.ha_material &&
    tr.ha_color_hex &&
    // AMS trays: only when filament is left. The external spool has no remain
    // value — a reported material means the printer has a spool configured there.
    (tr.is_external || (tr.ha_remaining !== null && parseFloat(tr.ha_remaining) > 0)) &&
    findBestSpoolMatch(tr, spools) === null
  )

  if (mismatches.length === 0) return null

  return (
    <div className="card border border-amber-800/50 bg-amber-950/20">
      <h3 className="text-sm font-semibold text-white mb-3 flex items-center gap-2">
        <AlertTriangle size={14} /> {t('dashboard.amsNoMatchCard')} — {printer.name}
      </h3>
      <div>
        {mismatches.map(tr => (
          <div key={tr.slot_key} className="flex items-center gap-3 py-2 border-b border-amber-800/30 last:border-0">
            <span
              className="w-3 h-3 rounded-full shrink-0 border border-white/20"
              style={{ background: tr.ha_color_hex ?? '#888' }}
            />
            <div className="min-w-0 flex-1">
              <p className="text-sm text-white">
                {formatSlotLabel(tr.slot_key, t)}
                <span className="text-gray-400 ml-2">{tr.ha_material}</span>
              </p>
            </div>
            <span className="text-xs text-gray-400 shrink-0">{t('dashboard.amsNoMatch')}</span>
          </div>
        ))}
      </div>
    </div>
  )
}

// ── Page ──────────────────────────────────────────────────────────────────────

export default function Dashboard() {
  const { t } = useTranslation()

  const { data: stats, isLoading } = useQuery<DashboardStats>({
    queryKey: ['dashboard'],
    queryFn: api.getDashboard,
    refetchInterval: 30_000,
  })

  const { data: printers = [] } = useQuery<PrinterConfig[]>({
    queryKey: ['printers'],
    queryFn: api.getPrinters,
  })

  const { data: spools = [] } = useQuery<Spool[]>({
    queryKey: ['spools'],
    queryFn: () => api.getSpools(),
  })

  if (isLoading) return <div className="text-gray-500 text-sm">{t('common.loading')}</div>
  if (!stats) return null

  const cloudPrinters = printers.filter(p => p.is_active && !!p.bambu_serial)

  return (
    <div className="space-y-6">
      <h2 className="text-lg font-bold">{t('dashboard.title')}</h2>

      {/* Running jobs — one card per active print (e.g. several printers at once) */}
      {stats.running_jobs.map(job => (
        <RunningJobCard key={job.id} job={job} printers={printers} />
      ))}

      {/* AMS mismatch warnings — one card per printer with unmatched trays */}
      {cloudPrinters.map(p => (
        <AMSPrinterAlert key={p.id} printer={p} spools={spools} />
      ))}

      {/* Combined inventory metrics */}
      <InventoryCard stats={stats} />

      <ChartSection stats={stats} />

      <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
        <div className="card">
          <h3 className="text-sm font-semibold text-gray-300 mb-3 flex items-center gap-2">
            <Printer size={14} /> {t('dashboard.recentPrints')}
          </h3>
          {stats.recent_prints.length === 0 ? (
            <p className="text-gray-500 text-sm">{t('dashboard.noPrints')}</p>
          ) : (
            stats.recent_prints.map(job => <PrintRow key={job.id} job={job} />)
          )}
        </div>

        <div className="card">
          <h3 className="text-sm font-semibold text-gray-300 mb-3 flex items-center gap-2">
            <AlertTriangle size={14} className="text-yellow-400" /> {t('dashboard.lowStockAlerts')}
          </h3>
          {stats.low_stock.length === 0 ? (
            <p className="text-gray-500 text-sm">{t('dashboard.allWellStocked')}</p>
          ) : (
            stats.low_stock.map(spool => (
              <div key={spool.id} className="flex items-center gap-3 py-2 border-b border-surface-3 last:border-0">
                <span className="w-3 h-3 rounded-full shrink-0" style={{ background: spool.color_hex }} />
                <div className="min-w-0 flex-1">
                  <p className="text-sm text-white truncate">
                    {spool.brand} {spool.material}{spool.subtype ? ` ${spool.subtype}` : ''} — {spool.color_name}
                  </p>
                  <div className="mt-1 h-1.5 rounded-full bg-surface-3 overflow-hidden">
                    <div className="h-full rounded-full bg-yellow-500" style={{ width: `${spool.remaining_pct}%` }} />
                  </div>
                </div>
                <span className="text-sm text-yellow-400 shrink-0">{spool.remaining_pct}%</span>
              </div>
            ))
          )}
        </div>
      </div>
    </div>
  )
}
