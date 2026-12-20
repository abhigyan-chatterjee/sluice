/**
 * Sluice desktop UI — sidebar-routed control page, minimal settings, and palette actions.
 *
 * Plain ESM with no build step: imports only `@hermes/plugin-sdk`, `react`, and
 * `react/jsx-runtime`, using `jsx()` / `jsxs()`. No `eval`, no dynamic imports, no
 * app-markup queries, no websockets, no secrets. Polls `/status` every 5 s while visible.
 */
import { useCallback, useEffect, useState } from 'react'
import { jsx, jsxs } from 'react/jsx-runtime'
import {
  PALETTE_AREA,
  ROUTES_AREA,
  SIDEBAR_NAV_AREA,
  Badge,
  Button,
  Input,
  ScrollArea,
  StatusDot,
  host
} from '@hermes/plugin-sdk'

const POLL_MS = 5000

const HEALTH_TONE = {
  ok: 'good',
  idle: 'muted',
  unconfigured: 'muted',
  disabled: 'muted',
  circuit: 'bad',
  quota: 'warn',
  error: 'bad'
}

const HEALTH_LABEL = {
  ok: 'ok',
  idle: 'idle',
  unconfigured: 'no key',
  disabled: 'off',
  circuit: 'circuit',
  quota: 'quota',
  error: 'error'
}

const TIER_VARIANT = {
  local: 'muted',
  keyless: 'muted',
  free: 'outline',
  paid: 'warn'
}

const NUMERIC_KEYS_ORDERED = [
  'per_backend_budget_ms',
  'total_budget_ms',
  'search_ttl_general',
  'search_ttl_news',
  'extract_ttl',
  'negative_ttl',
  'negative_ttl_hard',
  'domain_memory_ttl',
  'circuit_failures',
  'circuit_open_seconds',
  'circuit_quota_seconds',
  'cache_max_mb',
  'usage_retention_days'
]

const NUMERIC_KEYS = new Set([...NUMERIC_KEYS_ORDERED, 'search_fanout', 'reranker_timeout_ms', 'reranker_rrf_weight'])

function humanise(key) {
  const spaced = String(key).replace(/_/g, ' ')
  return spaced.charAt(0).toUpperCase() + spaced.slice(1)
}

function ms(value) {
  return typeof value === 'number' ? `${Math.round(value)} ms` : '—'
}

function usd(value) {
  return typeof value === 'number' ? `$${value.toFixed(4)}` : '—'
}

function pct(value) {
  return typeof value === 'number' && Number.isFinite(value) ? `${Math.round(value * 100)}%` : '—'
}

function avgCount(value) {
  return typeof value === 'number' && Number.isFinite(value)
    ? String(Math.round(value * 10) / 10)
    : '—'
}

function errorText(err) {
  if (!err) return ''
  return String((err && err.message) || err)
}

function every(ctx, fn, intervalMs) {
  if (typeof ctx.setInterval === 'function') return ctx.setInterval(fn, intervalMs)
  const handle = setInterval(fn, intervalMs)
  return () => clearInterval(handle)
}

function onVisible(ctx, fn) {
  if (typeof ctx.addEventListener !== 'function' || typeof document === 'undefined') return () => {}
  return ctx.addEventListener(document, 'visibilitychange', fn)
}

function isHidden() {
  return typeof document !== 'undefined' && document.visibilityState === 'hidden'
}

function parseCsv(raw) {
  return String(raw || '')
    .split(',')
    .map((item) => item.trim().toLowerCase())
    .filter(Boolean)
}

function useStatus(ctx) {
  const [state, setState] = useState({ data: null, error: '', loading: true, refreshing: false })

  const load = useCallback(async () => {
    try {
      const data = await ctx.rest('/status')
      if (data && data.ok === false) {
        setState((prev) => ({
          ...prev,
          error: String(data.error || 'status failed'),
          loading: false,
          refreshing: false
        }))
        return
      }
      setState({ data, error: '', loading: false, refreshing: false })
    } catch (err) {
      setState((prev) => ({ ...prev, error: errorText(err), loading: false, refreshing: false }))
    }
  }, [ctx])

  useEffect(() => {
    let active = true
    const tick = () => {
      if (!active || isHidden()) return
      void load()
    }
    tick()
    const stopTimer = every(ctx, tick, POLL_MS)
    const stopListener = onVisible(ctx, tick)
    return () => {
      active = false
      stopTimer()
      stopListener()
    }
  }, [ctx, load])

  const refresh = useCallback(async () => {
    setState((prev) => ({ ...prev, refreshing: true }))
    await load()
  }, [load])

  return { ...state, refresh }
}

function TopBar({ ctx, status, onRefresh, onProbeAll, probing }) {
  const [query, setQuery] = useState('')
  const [testing, setTesting] = useState(false)
  const [testResult, setTestResult] = useState(null)

  const totals = (status.data && status.data.totals) || {}
  const settings = (status.data && status.data.settings) || {}
  const activeDecisionProvider = String(settings.decision_model_provider || 'off').toLowerCase()
  const activeSlots = totals.active_slots || 0
  const calls = totals.calls || 0
  const spend = usd(totals.spend_usd || 0)

  const formatTestSummary = () => {
    if (!testResult) return ''
    if (!testResult.ok) return `Test failed: ${testResult.error || 'no backend answered'}`
    const parts = [
      `${testResult.backend || 'routed'} (${testResult.tier || '?'})`,
      ms(testResult.latency_ms),
      `${(testResult.rows || []).length} results`
    ]
    if (testResult.decision_model) {
      parts.push(`decision: ${testResult.decision_model}`)
    } else if (activeDecisionProvider !== 'off') {
      parts.push(`decision: ${activeDecisionProvider} (fallback)`)
    }
    const firstRow = (testResult.rows || [])[0] || {}
    const rerankerUsed = testResult.reranker || firstRow.reranker
    const rerankerRequested = testResult.reranker_requested || firstRow.reranker_requested
    const rerankerFallbackReason =
      testResult.reranker_fallback_reason || firstRow.reranker_fallback_reason
    const rankMs = testResult.reranker_elapsed_ms ?? firstRow.reranker_elapsed_ms
    if (rerankerUsed) {
      const timing = Number.isFinite(rankMs) ? ` (${rankMs} ms)` : ''
      parts.push(`rerank: ${rerankerUsed}${timing}`)
    }
    if (rerankerRequested && rerankerRequested !== rerankerUsed) {
      parts.push(`requested: ${rerankerRequested}`)
    }
    if (rerankerFallbackReason) {
      parts.push(`fallback: ${rerankerFallbackReason}`)
    }
    return parts.join(' · ')
  }

  const runTest = async () => {
    const text = query.trim() || 'sluice smoke test'
    if (testing) return
    setTesting(true)
    try {
      const payload = await ctx.rest('/test', { method: 'POST', body: { query: text, limit: 5 } })
      setTestResult(payload)
      await onRefresh()
    } catch (err) {
      setTestResult({ ok: false, error: errorText(err) })
    } finally {
      setTesting(false)
    }
  }

  return jsxs('div', {
    className: 'flex flex-col gap-3 border-b border-(--ui-stroke-secondary) pb-4',
    children: [
      jsxs('div', {
        className: 'flex flex-wrap items-center gap-3',
        children: [
          jsxs('div', {
            className: 'flex items-center gap-2',
            children: [
              jsx(StatusDot, { tone: status.error ? 'bad' : activeSlots > 0 ? 'good' : 'muted' }),
              jsx('h1', { className: 'text-sm font-semibold text-(--ui-text-primary)', children: 'Sluice' }),
              jsx('span', {
                className: 'text-xs text-(--ui-text-tertiary)',
                children: `${activeSlots} active · ${calls} calls · ${spend}`
              })
            ]
          }),
          jsx('span', { className: 'flex-1' }),
          jsxs('div', {
            className: 'flex items-center gap-1.5',
            children: [
              jsx(Input, {
                value: query,
                onChange: (event) => setQuery(event.target.value),
                placeholder: 'Test search query…',
                className: 'h-7 w-52 text-xs',
                onKeyDown: (event) => {
                  if (event.key === 'Enter') void runTest()
                }
              }),
              jsx(Button, {
                size: 'xs',
                variant: 'default',
                onClick: () => void runTest(),
                children: testing ? '…' : 'Test'
              }),
              jsx(Button, {
                size: 'xs',
                variant: 'outline',
                onClick: onProbeAll,
                children: probing ? 'Probing…' : 'Probe'
              }),
              jsx(Button, {
                size: 'xs',
                variant: 'outline',
                onClick: onRefresh,
                children: status.refreshing ? '…' : 'Refresh'
              }),
              jsx(Button, {
                size: 'xs',
                variant: 'ghost',
                onClick: () => {
                  if (typeof ctx.runAction === 'function') ctx.runAction('nav.settings')
                },
                children: 'Settings'
              })
            ]
          })
        ]
      }),
      testResult
        ? jsxs('div', {
            className: [
              'flex items-center gap-2 rounded border px-2.5 py-1.5 text-xs',
              testResult.ok
                ? 'border-(--ui-stroke-secondary) bg-(--ui-surface-inset) text-(--ui-text-secondary)'
                : 'border-destructive/40 bg-destructive/5 text-destructive'
            ].join(' '),
            children: [
              jsx('span', {
                className: 'font-medium',
                children: formatTestSummary()
              }),
              jsx('span', { className: 'flex-1' }),
              jsx(Button, {
                size: 'xs',
                variant: 'ghost',
                onClick: () => setTestResult(null),
                children: 'Dismiss'
              })
            ]
          })
        : null
    ]
  })
}

function RoutingTable({ ctx, status, onChanged }) {
  const routing = (status.data && status.data.routing) || {}
  const effective = routing.effective || []
  const mode = routing.mode || 'auto'

  const [dragIndex, setDragIndex] = useState(null)
  const [overIndex, setOverIndex] = useState(null)
  const [saving, setSaving] = useState(false)

  const saveOrder = async (nextSlots) => {
    setSaving(true)
    try {
      await ctx.rest('/settings', {
        method: 'POST',
        body: {
          values: {
            routing_mode: 'custom',
            routing_order: nextSlots.map((item) => item.slot_id).join(',')
          }
        }
      })
      await onChanged()
    } finally {
      setSaving(false)
    }
  }

  const setRoutingMode = async (nextMode) => {
    setSaving(true)
    try {
      await ctx.rest('/settings', {
        method: 'POST',
        body: { values: { routing_mode: nextMode } }
      })
      await onChanged()
    } finally {
      setSaving(false)
    }
  }

  const move = (from, to) => {
    if (to < 0 || to >= effective.length || from === to) return
    const copy = [...effective]
    const [moved] = copy.splice(from, 1)
    copy.splice(to, 0, moved)
    void saveOrder(copy)
  }

  return jsxs('section', {
    className: 'flex flex-col gap-2',
    children: [
      jsxs('div', {
        className: 'flex items-center gap-2',
        children: [
          jsx('h2', { className: 'text-xs font-medium text-(--ui-text-secondary)', children: 'Routing order' }),
          jsx('span', {
            className: 'text-[11px] text-(--ui-text-tertiary)',
            children: mode === 'custom' ? 'Drag rows to reorder priority' : 'Sorted by tier and latency'
          }),
          jsx('span', { className: 'flex-1' }),
          saving ? jsx('span', { className: 'text-[11px] text-(--ui-text-tertiary)', children: 'Saving…' }) : null,
          jsxs('div', {
            className: 'flex items-center gap-1',
            children: [
              jsx(Button, {
                size: 'xs',
                variant: mode === 'auto' ? 'default' : 'outline',
                onClick: () => void setRoutingMode('auto'),
                children: 'Auto'
              }),
              jsx(Button, {
                size: 'xs',
                variant: mode === 'custom' ? 'default' : 'outline',
                onClick: () => void setRoutingMode('custom'),
                children: 'Custom'
              })
            ]
          })
        ]
      }),
      effective.length
        ? jsx('div', {
            className: 'overflow-hidden rounded-md border border-(--ui-stroke-secondary)',
            children: jsxs('table', {
              className: 'w-full border-collapse text-xs',
              children: [
                jsx('thead', {
                  children: jsxs('tr', {
                    className: 'border-b border-(--ui-stroke-secondary) bg-(--ui-surface-inset) text-[11px] text-(--ui-text-tertiary)',
                    children: [
                      jsx('th', { className: 'w-8 py-1.5 pl-2 text-left font-medium', children: '#' }),
                      jsx('th', { className: 'py-1.5 text-left font-medium', children: 'Provider' }),
                      jsx('th', { className: 'py-1.5 text-left font-medium', children: 'Tier' }),
                      jsx('th', { className: 'py-1.5 text-left font-medium', children: 'Health' }),
                      jsx('th', { className: 'py-1.5 text-right font-medium', children: 'Score' }),
                      jsx('th', { className: 'py-1.5 text-right font-medium', children: 'p50' }),
                      jsx('th', { className: 'py-1.5 text-right font-medium', children: 'Calls' }),
                      jsx('th', { className: 'w-16 py-1.5 pr-2 text-right font-medium', children: 'Order' })
                    ]
                  })
                }),
                jsx('tbody', {
                  children: effective.map((item, idx) =>
                    jsxs(
                      'tr',
                      {
                        draggable: true,
                        onDragStart: () => setDragIndex(idx),
                        onDragOver: (event) => {
                          event.preventDefault()
                          if (overIndex !== idx) setOverIndex(idx)
                        },
                        onDrop: (event) => {
                          event.preventDefault()
                          if (dragIndex !== null && dragIndex !== idx) move(dragIndex, idx)
                          setDragIndex(null)
                          setOverIndex(null)
                        },
                        onDragEnd: () => {
                          setDragIndex(null)
                          setOverIndex(null)
                        },
                        className: [
                          'cursor-grab border-b border-(--ui-stroke-secondary)/50 last:border-b-0 transition-colors',
                          overIndex === idx && dragIndex !== idx
                            ? 'bg-(--ui-surface-hover)'
                            : 'hover:bg-(--ui-surface-hover)/60'
                        ].join(' '),
                        children: [
                          jsx('td', {
                            className: 'py-1.5 pl-2 text-(--ui-text-tertiary) tabular-nums',
                            children: `⋮⋮ ${idx + 1}`
                          }),
                          jsxs('td', {
                            className: 'py-1.5 font-medium text-(--ui-text-primary)',
                            children: [
                              item.label,
                              jsx('span', {
                                className: 'ml-1.5 text-[11px] font-normal text-(--ui-text-tertiary)',
                                children: item.mode
                              })
                            ]
                          }),
                          jsx('td', {
                            className: 'py-1.5',
                            children: jsx(Badge, {
                              variant: TIER_VARIANT[item.tier] || 'muted',
                              children: item.tier
                            })
                          }),
                          jsx('td', {
                            className: 'py-1.5',
                            children: jsxs('span', {
                              className: 'inline-flex items-center gap-1.5 text-(--ui-text-secondary)',
                              children: [
                                jsx(StatusDot, { tone: HEALTH_TONE[item.health] || 'muted' }),
                                HEALTH_LABEL[item.health] || item.health
                              ]
                            })
                          }),
                          jsx('td', {
                            className: 'py-1.5 text-right tabular-nums text-(--ui-text-tertiary)',
                            children: typeof item.decision_score === 'number' ? `${Math.round(item.decision_score * 100)}%` : '—'
                          }),
                          jsx('td', {
                            className: 'py-1.5 text-right tabular-nums text-(--ui-text-secondary)',
                            children: ms(item.latency_p50_ms)
                          }),
                          jsx('td', {
                            className: 'py-1.5 text-right tabular-nums text-(--ui-text-secondary)',
                            children: String(item.calls || 0)
                          }),
                          jsxs('td', {
                            className: 'py-1.5 pr-2 text-right',
                            children: [
                              jsx(Button, {
                                size: 'xs',
                                variant: 'ghost',
                                disabled: idx === 0,
                                onClick: () => move(idx, idx - 1),
                                children: '▲'
                              }),
                              jsx(Button, {
                                size: 'xs',
                                variant: 'ghost',
                                disabled: idx === effective.length - 1,
                                onClick: () => move(idx, idx + 1),
                                children: '▼'
                              })
                            ]
                          })
                        ]
                      },
                      item.slot_id
                    )
                  )
                })
              ]
            })
          })
        : jsx('div', {
            className: 'rounded-md border border-(--ui-stroke-secondary) px-3 py-3 text-xs text-(--ui-text-tertiary)',
            children: 'No active search providers. Enable a provider or add an API key below.'
          })
    ]
  })
}

function ComplementaritySection({ status }) {
  const complementarity = (status.data && status.data.complementarity) || {}
  const providers = (Array.isArray(complementarity.providers) ? complementarity.providers : []).filter(
    (item) => item && typeof item === 'object'
  )
  const pairs = (Array.isArray(complementarity.pairs) ? complementarity.pairs : []).filter(
    (item) => item && typeof item === 'object'
  )
  const recommended = (Array.isArray(complementarity.recommended_combos)
    ? complementarity.recommended_combos
    : []
  ).filter((item) => item && typeof item === 'object')
  const combos = recommended.length ? recommended : pairs.slice(0, 5)

  const headerCell = (children, right) =>
    jsx('th', {
      className: `py-1.5 ${right ? 'text-right' : 'text-left'} font-medium`,
      children
    })
  const valueCell = (children, right) =>
    jsx('td', {
      className: `py-1.5 tabular-nums text-(--ui-text-secondary) ${right ? 'text-right' : ''}`,
      children
    })

  return jsxs('section', {
    className: 'flex flex-col gap-3',
    children: [
      jsxs('div', {
        className: 'flex flex-wrap items-center gap-2',
        children: [
          jsx('h2', {
            className: 'text-xs font-medium text-(--ui-text-secondary)',
            children: 'Provider complementarity & learning'
          }),
          jsx('span', {
            className: 'text-[11px] text-(--ui-text-tertiary)',
            children: 'Learned result quality — separate from operational health above'
          })
        ]
      }),
      jsxs('div', {
        className: 'flex flex-col gap-1.5',
        children: [
          jsx('h3', {
            className: 'text-[11px] font-medium text-(--ui-text-tertiary)',
            children: 'Recommended combinations'
          }),
          combos.length
            ? jsx('div', {
                className:
                  'overflow-x-auto rounded-md border border-(--ui-stroke-secondary)',
                children: jsxs('table', {
                  className: 'w-full border-collapse text-xs',
                  children: [
                    jsx('thead', {
                      children: jsxs('tr', {
                        className:
                          'border-b border-(--ui-stroke-secondary) bg-(--ui-surface-inset) text-[11px] text-(--ui-text-tertiary)',
                        children: [
                          headerCell('Pair', false),
                          headerCell('Intent', false),
                          headerCell('Combined quality', true),
                          headerCell('Complementarity', true),
                          headerCell('Co-runs', true)
                        ]
                      })
                    }),
                    jsx('tbody', {
                      children: combos.map((pair, idx) =>
                        jsxs(
                          'tr',
                          {
                            className:
                              'border-b border-(--ui-stroke-secondary)/50 last:border-b-0',
                            children: [
                              jsx('td', {
                                className:
                                  'py-1.5 font-medium text-(--ui-text-primary)',
                                children: `${pair.slot_a || '—'} + ${pair.slot_b || '—'}`
                              }),
                              valueCell(pair.intent || '—', false),
                              valueCell(pct(pair.avg_combined_quality), true),
                              valueCell(pct(pair.complementarity), true),
                              valueCell(
                                typeof pair.co_runs === 'number' ? String(pair.co_runs) : '—',
                                true
                              )
                            ]
                          },
                          `${pair.slot_a || 'a'}:${pair.slot_b || 'b'}:${pair.intent || 'general'}:${idx}`
                        )
                      )
                    })
                  ]
                })
              })
            : jsx('div', {
                className:
                  'rounded-md border border-(--ui-stroke-secondary) px-3 py-3 text-xs text-(--ui-text-tertiary)',
                children:
                  'No fan-out comparisons recorded yet. Run searches with fan-out enabled to learn which providers complement each other.'
              })
        ]
      }),
      jsxs('div', {
        className: 'flex flex-col gap-1.5',
        children: [
          jsx('h3', {
            className: 'text-[11px] font-medium text-(--ui-text-tertiary)',
            children: 'Per-provider learning quality'
          }),
          providers.length
            ? jsx('div', {
                className:
                  'overflow-x-auto rounded-md border border-(--ui-stroke-secondary)',
                children: jsxs('table', {
                  className: 'w-full border-collapse text-xs',
                  children: [
                    jsx('thead', {
                      children: jsxs('tr', {
                        className:
                          'border-b border-(--ui-stroke-secondary) bg-(--ui-surface-inset) text-[11px] text-(--ui-text-tertiary)',
                        children: [
                          headerCell('Provider', false),
                          headerCell('Relevance', true),
                          headerCell('Authority', true),
                          headerCell('Completeness', true),
                          headerCell('Unique URLs', true),
                          headerCell('Overlap', true),
                          headerCell('Top-K %', true),
                          headerCell('Readability', true),
                          headerCell('Quality Score', true)
                        ]
                      })
                    }),
                    jsx('tbody', {
                      children: providers.map((provider, idx) =>
                        jsxs(
                          'tr',
                          {
                            className:
                              'border-b border-(--ui-stroke-secondary)/50 last:border-b-0',
                            children: [
                              jsx('td', {
                                className:
                                  'py-1.5 font-medium text-(--ui-text-primary)',
                                children: provider.slot || '—'
                              }),
                              valueCell(pct(provider.avg_relevance), true),
                              valueCell(pct(provider.avg_authority), true),
                              valueCell(pct(provider.avg_completeness), true),
                              valueCell(avgCount(provider.avg_unique_urls), true),
                              valueCell(pct(provider.avg_overlap), true),
                              valueCell(pct(provider.avg_top_k_contrib), true),
                              valueCell(pct(provider.readability_rate), true),
                              valueCell(pct(provider.quality_score), true)
                            ]
                          },
                          provider.slot || `provider-${idx}`
                        )
                      )
                    })
                  ]
                })
              })
            : jsx('div', {
                className:
                  'rounded-md border border-(--ui-stroke-secondary) px-3 py-3 text-xs text-(--ui-text-tertiary)',
                children:
                  'No per-provider learning data yet. Learned quality appears after providers return scored results.'
              })
        ]
      })
    ]
  })
}

function ProviderRow({ ctx, backend, settings, onChanged }) {
  const [editingKey, setEditingKey] = useState(false)
  const [keyDraft, setKeyDraft] = useState('')
  const [editingUrl, setEditingUrl] = useState(false)
  const [urlDraft, setUrlDraft] = useState(String(settings.searxng_url || ''))
  const [busy, setBusy] = useState(false)
  const [rowError, setRowError] = useState('')

  const slots = backend.slots || []
  const disabledList = parseCsv(settings.disabled_providers)

  const toggleSlot = async (slotId, currentlyEnabled) => {
    setBusy(true)
    setRowError('')
    try {
      const next = new Set(disabledList)
      const token = slotId.toLowerCase()
      if (currentlyEnabled) next.add(token)
      else next.delete(token)
      const res = await ctx.rest('/settings', {
        method: 'POST',
        body: { values: { disabled_providers: Array.from(next).join(',') } }
      })
      if (!res.ok) setRowError(res.error || 'Failed to update')
      await onChanged()
    } finally {
      setBusy(false)
    }
  }

  const setSearchLevel = async (key, value) => {
    if (busy) return
    setBusy(true)
    setRowError('')
    try {
      const res = await ctx.rest('/settings', {
        method: 'POST',
        body: { values: { [key]: value } }
      })
      if (!res.ok) setRowError(res.error || 'Failed to update mode')
      await onChanged()
    } finally {
      setBusy(false)
    }
  }

  const setPlan = async (plan) => {
    if (plan === backend.plan || busy) return
    setBusy(true)
    setRowError('')
    try {
      const res = await ctx.rest('/settings', {
        method: 'POST',
        body: { values: { [`plan_${backend.id}`]: plan } }
      })
      if (!res.ok) setRowError(res.error || 'Failed to update plan')
      await onChanged()
    } finally {
      setBusy(false)
    }
  }

  const saveKey = async (action = 'set') => {
    if (!backend.key_env || busy) return
    setBusy(true)
    setRowError('')
    try {
      const res = await ctx.rest('/keys', {
        method: 'POST',
        body: { env: backend.key_env, value: action === 'delete' ? '' : keyDraft, action }
      })
      if (!res.ok) {
        setRowError(res.error || 'Failed to save key')
        return
      }
      setKeyDraft('')
      setEditingKey(false)
      await onChanged()
    } finally {
      setBusy(false)
    }
  }

  const saveSearxngUrl = async () => {
    if (busy) return
    setBusy(true)
    setRowError('')
    try {
      const res = await ctx.rest('/settings', {
        method: 'POST',
        body: { values: { searxng_url: urlDraft.trim() } }
      })
      if (!res.ok) {
        setRowError(res.error || 'Invalid URL')
        return
      }
      setEditingUrl(false)
      await onChanged()
    } finally {
      setBusy(false)
    }
  }

  const keylessSlot = slots.find((s) => s.mode === 'keyless')
  const keyedSlot = slots.find((s) => s.mode === 'keyed')
  const localSlot = slots.find((s) => s.mode === 'local')
  const searchLevel = backend.search_level

  const visibleError = rowError || (backend.health !== 'ok' && backend.health !== 'disabled' ? backend.last_error : '')

  return jsxs('div', {
    className: 'flex flex-col gap-1.5 border-b border-(--ui-stroke-secondary)/60 px-3 py-2 last:border-b-0',
    children: [
      jsxs('div', {
        className: 'flex flex-wrap items-center gap-2',
        children: [
          jsx(StatusDot, { tone: HEALTH_TONE[backend.health] || 'muted' }),
          jsx('span', { className: 'w-24 text-xs font-medium text-(--ui-text-primary)', children: backend.label }),
          jsxs('div', {
            className: 'flex flex-wrap items-center gap-1',
            children: [
              backend.id === 'searxng' && localSlot
                ? jsx(Button, {
                    size: 'xs',
                    variant: localSlot.enabled && !localSlot.missing ? 'default' : 'outline',
                    onClick: () => void toggleSlot(localSlot.id, localSlot.enabled),
                    children: localSlot.enabled ? 'Local: On' : 'Local: Off'
                  })
                : null,
              keylessSlot
                ? jsx(Button, {
                    size: 'xs',
                    variant: keylessSlot.enabled ? 'default' : 'outline',
                    onClick: () => void toggleSlot(keylessSlot.id, keylessSlot.enabled),
                    children: keylessSlot.enabled ? 'Keyless: On' : 'Keyless: Off'
                  })
                : null,
              keyedSlot
                ? jsx(Button, {
                    size: 'xs',
                    variant: keyedSlot.enabled && backend.key_present ? 'default' : 'outline',
                    onClick: () => void toggleSlot(keyedSlot.id, keyedSlot.enabled),
                    children: keyedSlot.enabled ? 'Keyed: On' : 'Keyed: Off'
                  })
                : null,
              keyedSlot
                ? jsxs('div', {
                    className: 'ml-1 inline-flex rounded border border-(--ui-stroke-secondary) p-0.5',
                    children: [
                      jsx(Button, {
                        size: 'xs',
                        variant: backend.plan === 'free' ? 'default' : 'ghost',
                        onClick: () => void setPlan('free'),
                        children: 'Free'
                      }),
                      jsx(Button, {
                        size: 'xs',
                        variant: backend.plan === 'paid' ? 'default' : 'ghost',
                        onClick: () => void setPlan('paid'),
                        children: 'Paid'
                      })
                    ]
                  })
                : null
            ]
          }),
          jsx('span', { className: 'flex-1' }),
          searchLevel
            ? jsx('select', {
                value: searchLevel.value,
                onChange: (event) => void setSearchLevel(searchLevel.key, event.target.value),
                className: 'h-6 rounded border border-(--ui-stroke-secondary) bg-(--ui-surface-inset) px-1.5 text-[11px] text-(--ui-text-secondary)',
                children: (searchLevel.options || []).map((opt) =>
                  jsx('option', { value: opt, children: opt }, opt)
                )
              })
            : null,
          backend.id === 'searxng'
            ? jsx(Button, {
                size: 'xs',
                variant: 'outline',
                onClick: () => {
                  setUrlDraft(String(settings.searxng_url || ''))
                  setEditingUrl((v) => !v)
                },
                children: settings.searxng_url ? 'URL set' : '+ URL'
              })
            : null,
          backend.key_env
            ? jsx(Button, {
                size: 'xs',
                variant: backend.key_present ? 'outline' : 'ghost',
                onClick: () => {
                  setKeyDraft('')
                  setEditingKey((v) => !v)
                },
                children: backend.key_present ? 'Key set · Edit' : '+ API key'
              })
            : jsx('span', { className: 'text-[11px] text-(--ui-text-tertiary)', children: 'No key needed' })
        ]
      }),
      editingKey
        ? jsxs('div', {
            className: 'flex items-center gap-1.5 pl-4 pt-1',
            children: [
              jsx(Input, {
                type: 'password',
                value: keyDraft,
                onChange: (event) => setKeyDraft(event.target.value),
                placeholder: `Paste ${backend.key_env}…`,
                className: 'h-7 flex-1 text-xs',
                onKeyDown: (event) => {
                  if (event.key === 'Enter') void saveKey('set')
                }
              }),
              jsx(Button, {
                size: 'xs',
                variant: 'default',
                onClick: () => void saveKey('set'),
                children: busy ? '…' : 'Save'
              }),
              backend.key_present
                ? jsx(Button, {
                    size: 'xs',
                    variant: 'outline',
                    onClick: () => void saveKey('delete'),
                    children: 'Remove'
                  })
                : null,
              jsx(Button, {
                size: 'xs',
                variant: 'ghost',
                onClick: () => {
                  setEditingKey(false)
                  setKeyDraft('')
                },
                children: 'Cancel'
              })
            ]
          })
        : null,
      editingUrl
        ? jsxs('div', {
            className: 'flex items-center gap-1.5 pl-4 pt-1',
            children: [
              jsx(Input, {
                value: urlDraft,
                onChange: (event) => setUrlDraft(event.target.value),
                placeholder: 'http://127.0.0.1:8888',
                className: 'h-7 flex-1 text-xs',
                onKeyDown: (event) => {
                  if (event.key === 'Enter') void saveSearxngUrl()
                }
              }),
              jsx(Button, {
                size: 'xs',
                variant: 'default',
                onClick: () => void saveSearxngUrl(),
                children: busy ? '…' : 'Save'
              }),
              jsx(Button, {
                size: 'xs',
                variant: 'ghost',
                onClick: () => setEditingUrl(false),
                children: 'Cancel'
              })
            ]
          })
        : null,
      visibleError
        ? jsx('div', {
            className: 'truncate pl-4 text-[11px] text-destructive',
            children: visibleError
          })
        : null
    ]
  })
}

function ProvidersSection({ ctx, status, onChanged }) {
  const backends = ((status.data && status.data.backends) || []).filter(
    (b) => b.id !== 'searxng' || Boolean(String(((status.data && status.data.settings) || {}).searxng_url || '').trim())
  )
  const settings = (status.data && status.data.settings) || {}

  return jsxs('section', {
    className: 'flex flex-col gap-2',
    children: [
      jsxs('div', {
        className: 'flex items-center justify-between',
        children: [
          jsx('h2', { className: 'text-xs font-medium text-(--ui-text-secondary)', children: 'Providers' }),
          jsx('span', {
            className: 'text-[11px] text-(--ui-text-tertiary)',
            children: 'Enable keyless, keyed (free/paid), or both simultaneously'
          })
        ]
      }),
      jsx('div', {
        className: 'rounded-md border border-(--ui-stroke-secondary)',
        children: backends.length
          ? backends.map((backend) =>
              jsx(ProviderRow, { ctx, backend, settings, onChanged }, backend.id)
            )
          : jsx('div', {
              className: 'px-3 py-3 text-xs text-(--ui-text-tertiary)',
              children: status.loading ? 'Loading…' : 'No providers available.'
            })
      })
    ]
  })
}

function HandoffsBanner({ ctx, status, onChanged }) {
  const [busyId, setBusyId] = useState('')
  const handoffs = (status.data && status.data.handoffs) || []
  if (!handoffs.length) return null

  const resolve = async (id, action) => {
    if (busyId) return
    setBusyId(id)
    try {
      await ctx.rest(`/handoffs/${id}/resolve`, { method: 'POST', body: { action } })
      await onChanged()
    } finally {
      setBusyId('')
    }
  }

  return jsxs('section', {
    className: 'flex flex-col gap-2 rounded-md border border-(--ui-stroke-secondary) bg-(--ui-surface-inset)/40 p-3',
    children: [
      jsxs('div', {
        className: 'flex items-center gap-2',
        children: [
          jsx(Badge, { variant: 'warn', children: 'WAIT' }),
          jsx('span', { className: 'text-xs font-medium text-(--ui-text-primary)', children: 'Waiting on you' }),
          jsx('span', {
            className: 'text-[11px] text-(--ui-text-tertiary)',
            children: 'Complete the step in your browser, then click Continue.'
          })
        ]
      }),
      ...handoffs.map((h) =>
        jsxs(
          'div',
          {
            className: 'flex flex-wrap items-center gap-2 rounded border border-(--ui-stroke-secondary)/70 px-2.5 py-1.5 text-[11px]',
            children: [
              jsx(Badge, { variant: 'outline', children: h.block_class }),
              jsx('span', { className: 'min-w-0 flex-1 truncate font-medium text-(--ui-text-primary)', title: h.url, children: h.url }),
              jsx('a', {
                href: h.url,
                target: '_blank',
                rel: 'noreferrer',
                className: 'text-(--ui-text-secondary) underline hover:text-(--ui-text-primary)',
                children: 'Open'
              }),
              jsx(Button, {
                size: 'xs',
                variant: 'default',
                onClick: () => void resolve(h.id, 'continue'),
                children: busyId === h.id ? '…' : 'Continue'
              }),
              jsx(Button, {
                size: 'xs',
                variant: 'ghost',
                onClick: () => void resolve(h.id, 'dismiss'),
                children: 'Dismiss'
              })
            ]
          },
          h.id
        )
      )
    ]
  })
}

function SystemDrawer({ ctx, status, onChanged }) {
  const [open, setOpen] = useState(false)
  const [jobMessage, setJobMessage] = useState('')
  const [cdpTabs, setCdpTabs] = useState([])
  const [tabsBusy, setTabsBusy] = useState(false)
  const [lcppBusy, setLcppBusy] = useState('')
  const [installBusy, setInstallBusy] = useState('')

  const browsers = (status.data && status.data.browsers) || {}
  const settings = (status.data && status.data.settings) || {}
  const jobs = (status.data && status.data.jobs) || []
  const details = browsers.details || {}
  const cdpUrl = details.cdp_url
  const cdpBrowser = details.cdp_browser
  const rerankerMode = String(settings.reranker_mode || 'local').toLowerCase()
  const decisionProvider = String(settings.decision_model_provider || 'off').toLowerCase()
  const rerankerState = details.llamacpp_reranker_state || (browsers.llamacpp_reranker ? 'ready' : 'stopped')
  const decisionState = details.llamacpp_decision_state || (browsers.llamacpp_decision ? 'ready' : 'stopped')
  const camofoxState = details.camofox_state || (browsers.camofox_server ? 'ready' : 'stopped')
  const camofoxInstalled = details.camofox_installed === 'true'
  const activeInstallJob = (target) =>
    jobs.find((j) => j && j.kind === 'install' && j.target === target && (j.status === 'queued' || j.status === 'running')) || null
  const playwrightJob = activeInstallJob('playwright')
  const camofoxJob = activeInstallJob('camofox')
  const llamacppJob = activeInstallJob('llamacpp')
  const showRerankerLocal = Boolean(browsers.llamacpp_binary) && (rerankerMode === 'llamacpp' || rerankerState !== 'stopped')
  const showDecisionLocal = Boolean(browsers.llamacpp_binary) && (decisionProvider === 'llamacpp' || decisionState !== 'stopped')
  const isApiDecision = ['gemini', 'openai', 'typesafe'].includes(decisionProvider) && decisionState === 'stopped'
  const engineErrors = [
    showRerankerLocal && details.llamacpp_reranker_error ? `Reranker: ${details.llamacpp_reranker_error}` : '',
    showDecisionLocal && details.llamacpp_decision_error ? `Decision: ${details.llamacpp_decision_error}` : '',
    details.camofox_error ? `Camofox: ${details.camofox_error}` : ''
  ].filter(Boolean)
  const cache = (status.data && status.data.cache) || {}
  const handoffs = (status.data && status.data.handoffs) || []
  const domains = ((status.data && status.data.domains) || []).filter(
    (entry) => entry && entry.block_class && entry.block_class !== 'ok'
  )

  const loadTabs = useCallback(async () => {
    if (!cdpUrl || !browsers.cdp_server) {
      setCdpTabs([])
      return
    }
    setTabsBusy(true)
    try {
      const res = await ctx.rest('/cdp/tabs')
      setCdpTabs((res && res.tabs) || [])
    } catch (err) {
      setJobMessage(errorText(err))
    } finally {
      setTabsBusy(false)
    }
  }, [ctx, cdpUrl, browsers.cdp_server])

  useEffect(() => {
    if (open && cdpUrl && browsers.cdp_server) {
      void loadTabs()
    }
  }, [open, cdpUrl, browsers.cdp_server, loadTabs])

  useEffect(() => {
    const polling =
      rerankerState === 'starting' ||
      decisionState === 'starting' ||
      camofoxState === 'starting' ||
      Boolean(playwrightJob) ||
      Boolean(camofoxJob) ||
      Boolean(llamacppJob)
    if (!open || !polling) return undefined
    const timer = setInterval(() => {
      void onChanged()
    }, 2500)
    return () => clearInterval(timer)
  }, [open, rerankerState, decisionState, camofoxState, playwrightJob, camofoxJob, llamacppJob, onChanged])

  const toggleLend = async (tab) => {
    const res = await ctx.rest('/cdp/tabs/lend', {
      method: 'POST',
      body: {
        target_id: tab.id,
        url: tab.url,
        title: tab.title,
        action: tab.lent ? 'unlend' : 'lend'
      }
    })
    if (res && res.ok) {
      await loadTabs()
      await onChanged()
    }
  }

  const runInstall = async (target, action = 'install') => {
    if (installBusy) return
    setInstallBusy(target)
    setJobMessage(`${action} ${target}…`)
    try {
      const res = await ctx.rest('/install', { method: 'POST', body: { target, action } })
      if (!res.ok) {
        setJobMessage(`error: ${res.error || 'failed'}`)
      } else if (action === 'stop') {
        setJobMessage(`${target}: stopped`)
      } else if (action === 'start') {
        setJobMessage(
          res.already_running
            ? `${target}: already running (pid ${res.pid || '?'})`
            : `${target}: starting (pid ${res.pid || '?'})`
        )
      } else if (res.already_running) {
        setJobMessage(`${target}: install already running`)
      } else if (res.started) {
        setJobMessage(`${target}: installing…`)
      } else {
        setJobMessage(res.note || `${target}: ${res.action || 'done'}`)
      }
      await onChanged()
    } catch (err) {
      setJobMessage(errorText(err))
    } finally {
      setInstallBusy('')
    }
  }

  const clearCache = async () => {
    const res = await ctx.rest('/cache/clear', { method: 'POST', body: {} })
    setJobMessage(`Cleared ${res.sluice_rows || 0} cached entries`)
    await onChanged()
  }

  const runLlamacpp = async (kind, action) => {
    if (lcppBusy) return
    setLcppBusy(kind)
    setJobMessage(`${action} llama.cpp ${kind}…`)
    try {
      const res = await ctx.rest('/llamacpp', { method: 'POST', body: { kind, action } })
      if (!res.ok) {
        setJobMessage(`error: ${res.error || 'failed'}`)
      } else if (action === 'stop') {
        setJobMessage(`llama.cpp ${kind}: stopped`)
      } else if (res.already_running) {
        setJobMessage(`llama.cpp ${kind}: already running (pid ${res.pid || '?'})`)
      } else {
        setJobMessage(`llama.cpp ${kind}: starting (pid ${res.pid || '?'})`)
      }
      await onChanged()
    } catch (err) {
      setJobMessage(errorText(err))
    } finally {
      setLcppBusy('')
    }
  }

  const mark = (ok) => (ok ? '✓' : '—')

  return jsxs('section', {
    className: 'rounded-md border border-(--ui-stroke-secondary)',
    children: [
      jsxs('button', {
        type: 'button',
        className: 'flex w-full items-center gap-2 px-3 py-2 text-left text-xs text-(--ui-text-secondary) hover:bg-(--ui-surface-hover)/50',
        onClick: () => setOpen((v) => !v),
        children: [
          jsx('span', { children: open ? '▾' : '▸' }),
          jsx('span', {
            className: 'font-medium',
            children: `Engines (Playwright ${mark(browsers.playwright_chromium)} · Chrome ${mark(browsers.packaged_chromium)} · Camofox ${mark(browsers.camofox_server)} · llama.cpp ${mark(browsers.llamacpp_binary)}${cdpUrl ? ` · CDP ${mark(browsers.cdp_server)}` : ''})`
          }),
          jsx('span', { className: 'text-(--ui-text-tertiary)', children: `· Blocked domains (${domains.length})` }),
          jsx('span', { className: 'text-(--ui-text-tertiary)', children: `· Cache (${cache.live_rows || 0} live)` }),
          handoffs.length
            ? jsx('span', { className: 'text-(--ui-text-secondary)', children: `· ${handoffs.length} WAIT` })
            : null
        ]
      }),
      open
        ? jsxs('div', {
            className: 'flex flex-col gap-3 border-t border-(--ui-stroke-secondary) px-3 py-2.5 text-xs',
            children: [
              jsxs('div', {
                className: 'flex flex-wrap items-center gap-2',
                children: [
                  jsx(Badge, { variant: browsers.playwright_chromium ? 'outline' : 'muted', children: `Playwright ${mark(browsers.playwright_chromium)}` }),
                  !browsers.playwright_chromium
                    ? jsx(Button, {
                        size: 'xs',
                        variant: 'outline',
                        disabled: Boolean(playwrightJob) || installBusy === 'playwright',
                        onClick: () => void runInstall('playwright'),
                        children: playwrightJob ? 'Installing Playwright…' : 'Install Playwright'
                      })
                    : null,
                  jsx(Badge, {
                    variant: camofoxState === 'ready' ? 'outline' : 'muted',
                    children:
                      camofoxState === 'ready'
                        ? 'Camofox ✓'
                        : camofoxState === 'starting'
                          ? 'Camofox starting…'
                          : camofoxInstalled
                            ? 'Camofox (installed)'
                            : 'Camofox —'
                  }),
                  camofoxState === 'ready' || camofoxState === 'starting'
                    ? jsx(Button, {
                        size: 'xs',
                        variant: 'outline',
                        disabled: installBusy === 'camofox',
                        onClick: () => void runInstall('camofox', 'stop'),
                        children: 'Stop Camofox'
                      })
                    : camofoxJob
                      ? jsx(Button, { size: 'xs', variant: 'outline', disabled: true, children: 'Installing Camofox…' })
                      : camofoxInstalled
                        ? jsx(Button, {
                            size: 'xs',
                            variant: 'outline',
                            disabled: installBusy === 'camofox',
                            onClick: () => void runInstall('camofox', 'start'),
                            children: 'Start Camofox'
                          })
                        : jsx(Button, {
                            size: 'xs',
                            variant: 'outline',
                            disabled: installBusy === 'camofox',
                            onClick: () => void runInstall('camofox', 'install'),
                            children: 'Install Camofox'
                          }),
                  cdpUrl
                    ? jsx(Badge, { variant: browsers.cdp_server ? 'outline' : 'muted', children: `${cdpBrowser || 'CDP'} ${mark(browsers.cdp_server)}` })
                    : null,
                  jsx(Badge, {
                    variant: browsers.llamacpp_binary ? 'outline' : 'muted',
                    children: `llama.cpp ${mark(browsers.llamacpp_binary)}${details.llamacpp_source ? ` (${details.llamacpp_source})` : ''}`
                  }),
                  showRerankerLocal
                    ? jsxs('div', {
                        className: 'inline-flex items-center gap-1',
                        children: [
                          rerankerState === 'starting'
                            ? jsx(Badge, { variant: 'muted', children: 'Reranker starting…' })
                            : rerankerState === 'ready'
                              ? jsx(Badge, { variant: 'outline', children: 'Reranker ready' })
                              : null,
                          jsx(Button, {
                            size: 'xs',
                            variant: 'outline',
                            disabled: lcppBusy === 'reranker',
                            onClick: () => void runLlamacpp('reranker', rerankerState === 'stopped' ? 'start' : 'stop'),
                            children: rerankerState === 'stopped' ? 'Start Reranker' : 'Stop Reranker'
                          })
                        ]
                      })
                    : null,
                  showDecisionLocal
                    ? jsxs('div', {
                        className: 'inline-flex items-center gap-1',
                        children: [
                          decisionState === 'starting'
                            ? jsx(Badge, { variant: 'muted', children: 'Decision starting…' })
                            : decisionState === 'ready'
                              ? jsx(Badge, { variant: 'outline', children: 'Decision ready' })
                              : null,
                          jsx(Button, {
                            size: 'xs',
                            variant: 'outline',
                            disabled: lcppBusy === 'decision',
                            onClick: () => void runLlamacpp('decision', decisionState === 'stopped' ? 'start' : 'stop'),
                            children: decisionState === 'stopped' ? 'Start Decision' : 'Stop Decision'
                          })
                        ]
                      })
                    : null,
                  isApiDecision
                    ? jsx(Badge, { variant: 'outline', children: `Decision: ${decisionProvider} (API)` })
                    : null,
                  !browsers.llamacpp_binary && (rerankerMode === 'llamacpp' || decisionProvider === 'llamacpp')
                    ? jsx(Button, {
                        size: 'xs',
                        variant: 'outline',
                        disabled: Boolean(llamacppJob) || installBusy === 'llamacpp',
                        onClick: () => void runInstall('llamacpp'),
                        children: llamacppJob ? 'Installing llama.cpp…' : 'Install llama.cpp'
                      })
                    : null,
                  jsx('span', { className: 'flex-1' }),
                  jsx(Button, { size: 'xs', variant: 'outline', onClick: () => void clearCache(), children: 'Clear cache' })
                ]
              }),
              engineErrors.length
                ? jsx('div', { className: 'text-[11px] text-destructive', children: engineErrors.join(' · ') })
                : null,
              cdpUrl && browsers.cdp_server
                ? jsxs('div', {
                    className: 'flex flex-col gap-1.5 rounded border border-(--ui-stroke-secondary)/70 p-2',
                    children: [
                      jsxs('div', {
                        className: 'flex items-center justify-between',
                        children: [
                          jsx('span', { className: 'text-[11px] font-medium text-(--ui-text-secondary)', children: 'Browser tabs (Lend to agent)' }),
                          jsx(Button, { size: 'xs', variant: 'ghost', onClick: () => void loadTabs(), children: tabsBusy ? '…' : 'Refresh tabs' })
                        ]
                      }),
                      cdpTabs.length
                        ? cdpTabs.slice(0, 12).map((tab) =>
                            jsxs(
                              'div',
                              {
                                className: 'flex items-center gap-2 text-[11px]',
                                children: [
                                  jsx(Button, {
                                    size: 'xs',
                                    variant: tab.lent ? 'default' : 'outline',
                                    onClick: () => void toggleLend(tab),
                                    children: tab.lent ? 'ON' : 'Lend'
                                  }),
                                  jsx('span', { className: 'min-w-0 flex-1 truncate text-(--ui-text-primary)', title: tab.url, children: tab.title || tab.url }),
                                  jsx('span', { className: 'max-w-[180px] truncate text-(--ui-text-tertiary)', children: tab.url })
                                ]
                              },
                              tab.id || tab.url
                            )
                          )
                        : jsx('div', { className: 'text-[11px] text-(--ui-text-tertiary)', children: 'No open http(s) tabs found.' })
                    ]
                  })
                : null,
              jobMessage ? jsx('div', { className: 'text-[11px] text-(--ui-text-secondary)', children: jobMessage }) : null,
              domains.length
                ? jsxs('div', {
                    className: 'flex flex-col gap-1',
                    children: [
                      jsx('div', { className: 'text-[11px] font-medium text-(--ui-text-tertiary)', children: 'Challenged domains' }),
                      ...domains.slice(0, 10).map((entry) =>
                        jsxs(
                          'div',
                          {
                            className: 'flex items-center gap-2 text-[11px]',
                            children: [
                              jsx(Badge, { variant: 'warn', children: entry.block_class }),
                              jsx('span', { className: 'flex-1 truncate text-(--ui-text-primary)', children: entry.domain }),
                              jsx('span', {
                                className: 'text-(--ui-text-tertiary)',
                                children: entry.stage_that_worked ? `via ${entry.stage_that_worked}` : 'stopped'
                              })
                            ]
                          },
                          entry.domain
                        )
                      )
                    ]
                  })
                : jsx('div', { className: 'text-[11px] text-(--ui-text-tertiary)', children: 'No challenged domains remembered.' })
            ]
          })
        : null
    ]
  })
}

function SluicePage({ ctx }) {
  const status = useStatus(ctx)
  const [probing, setProbing] = useState(false)

  const probeAll = async () => {
    if (probing) return
    setProbing(true)
    try {
      await ctx.rest('/probe', { method: 'POST', body: {} })
      await status.refresh()
    } finally {
      setProbing(false)
    }
  }

  return jsx(ScrollArea, {
    className: 'h-full',
    children: jsxs('div', {
      className: 'mx-auto flex max-w-4xl flex-col gap-5 px-6 py-5 text-xs text-(--ui-text-primary)',
      children: [
        jsx(TopBar, {
          ctx,
          status,
          onRefresh: () => void status.refresh(),
          onProbeAll: () => void probeAll(),
          probing
        }),
        jsx(HandoffsBanner, { ctx, status, onChanged: status.refresh }),
        status.error
          ? jsx('div', {
              className: 'rounded border border-destructive/40 bg-destructive/5 px-3 py-2 text-xs text-destructive',
              children: status.error
            })
          : null,
        jsx(RoutingTable, { ctx, status, onChanged: status.refresh }),
        jsx(ComplementaritySection, { status }),
        jsx(ProvidersSection, { ctx, status, onChanged: status.refresh }),
        jsx(SystemDrawer, { ctx, status, onChanged: status.refresh })
      ]
    })
  })
}

function Field({ label, value, onChange, hint, placeholder }) {
  return jsxs('label', {
    className: 'flex flex-col gap-1',
    style: { display: 'flex', flexDirection: 'column', gap: '5px' },
    children: [
      jsx('span', { className: 'text-xs font-medium text-(--ui-text-secondary)', children: label }),
      jsx(Input, {
        value,
        placeholder,
        onChange: (event) => onChange(event.target.value),
        className: 'h-8 text-xs',
        style: { height: '32px', padding: '0 10px', borderRadius: '6px' }
      }),
      hint ? jsx('span', { className: 'text-[11px] leading-snug text-(--ui-text-tertiary)', children: hint }) : null
    ]
  })
}

function SelectField({ label, value, onChange, hint, options }) {
  return jsxs('label', {
    className: 'flex flex-col gap-1',
    style: { display: 'flex', flexDirection: 'column', gap: '5px' },
    children: [
      jsx('span', { className: 'text-xs font-medium text-(--ui-text-secondary)', children: label }),
      jsx('select', {
        value,
        onChange: (event) => onChange(event.target.value),
        className: 'h-8 rounded border border-(--ui-stroke-secondary) bg-(--ui-surface-inset) px-2 text-xs text-(--ui-text-primary)',
        style: { height: '32px', padding: '0 10px', borderRadius: '6px' },
        children: options.map((opt) => jsx('option', { value: opt.value, children: opt.label }, opt.value))
      }),
      hint ? jsx('span', { className: 'text-[11px] leading-snug text-(--ui-text-tertiary)', children: hint }) : null
    ]
  })
}

function SettingSwitch({ label, description, checked, onChange }) {
  const on = Boolean(checked)
  return jsxs('div', {
    className: 'flex items-center justify-between gap-4 py-1',
    style: { display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: '16px', padding: '2px 0' },
    children: [
      jsxs('div', {
        className: 'min-w-0 flex-1',
        style: { flex: 1, minWidth: 0 },
        children: [
          jsx('div', { className: 'text-xs font-medium text-(--ui-text-primary)', children: label }),
          description
            ? jsx('div', { className: 'mt-0.5 text-[11px] leading-snug text-(--ui-text-tertiary)', children: description })
            : null
        ]
      }),
      jsx('button', {
        type: 'button',
        role: 'switch',
        'aria-checked': on,
        onClick: () => onChange(!on),
        className: on
          ? 'relative inline-flex shrink-0 cursor-pointer items-center rounded-full bg-(--ui-text-primary) transition-colors'
          : 'relative inline-flex shrink-0 cursor-pointer items-center rounded-full border border-(--ui-stroke-secondary) bg-(--ui-surface-inset) transition-colors',
        style: {
          width: '36px',
          height: '20px',
          borderRadius: '9999px',
          padding: '2px',
          flexShrink: 0,
          display: 'inline-flex',
          alignItems: 'center',
          justifyContent: on ? 'flex-end' : 'flex-start'
        },
        children: jsx('span', {
          className: on ? 'rounded-full bg-(--ui-surface-base)' : 'rounded-full bg-(--ui-text-tertiary)',
          style: { width: '14px', height: '14px', borderRadius: '9999px', display: 'block' }
        })
      })
    ]
  })
}

function SettingsCard({ title, subtitle, children }) {
  return jsxs('section', {
    className: 'rounded-md border border-(--ui-stroke-secondary)',
    style: {
      padding: '16px 18px',
      borderRadius: '8px',
      display: 'flex',
      flexDirection: 'column',
      gap: '14px'
    },
    children: [
      jsxs('div', {
        className: 'border-b border-(--ui-stroke-secondary)/60 pb-2',
        style: { paddingBottom: '8px' },
        children: [
          jsx('div', { className: 'text-xs font-semibold text-(--ui-text-primary)', children: title }),
          subtitle
            ? jsx('div', { className: 'mt-0.5 text-[11px] text-(--ui-text-tertiary)', children: subtitle })
            : null
        ]
      }),
      ...children
    ]
  })
}

function SettingsPage({ ctx }) {
  const [payload, setPayload] = useState(null)
  const [draft, setDraft] = useState({})
  const [message, setMessage] = useState('')
  const [commands, setCommands] = useState([])
  const [showAdvanced, setShowAdvanced] = useState(false)
  const [busy, setBusy] = useState(false)

  const load = useCallback(async () => {
    try {
      const data = await ctx.rest('/settings')
      setPayload(data)
      setDraft({ ...(data.values || {}) })
    } catch (err) {
      setMessage(errorText(err))
    }
  }, [ctx])

  useEffect(() => {
    void load()
  }, [load])

  const setValue = (key) => (value) => setDraft((prev) => ({ ...prev, [key]: value }))

  const save = async () => {
    setBusy(true)
    setMessage('')
    try {
      const values = {}
      Object.keys(draft).forEach((key) => {
        if (!payload || draft[key] === (payload.values || {})[key]) return
        if (NUMERIC_KEYS.has(key)) {
          const parsed = Number(draft[key])
          if (Number.isFinite(parsed)) values[key] = Math.trunc(parsed)
        } else {
          values[key] = draft[key]
        }
      })
      if (!Object.keys(values).length) {
        setMessage('Nothing changed.')
        return
      }
      const result = await ctx.rest('/settings', { method: 'POST', body: { values } })
      setMessage(result.ok ? `Saved: ${(result.written || []).join(', ')}` : `Refused: ${result.error}`)
      if (result.ok) await load()
    } catch (err) {
      setMessage(errorText(err))
    } finally {
      setBusy(false)
    }
  }

  const values = draft
  const schema = (payload && payload.schema) || {}
  const meta = (key) => ({
    label: (schema[key] && schema[key].label) || humanise(key),
    description: (schema[key] && schema[key].description) || ''
  })
  const searxngError = (payload && payload.searxng_url_error) || ''
  const cdpError = (payload && payload.cdp_url_error) || ''
  const ollamaError = (payload && payload.reranker_ollama_url_error) || ''
  const decisionLocalError = (payload && payload.decision_local_url_error) || ''
  const llamacppRerankError = (payload && payload.reranker_llamacpp_url_error) || ''

  const showRoutes = async () => {
    try {
      const result = await ctx.rest('/setup', { method: 'POST', body: {} })
      setCommands(((result && result.routes) || []).map((route) => route.command.join(' ')))
    } catch (err) {
      setMessage(errorText(err))
    }
  }

  const applyRoutes = async () => {
    setBusy(true)
    try {
      const result = await ctx.rest('/setup', { method: 'POST', body: { apply: true } })
      setMessage(result.ok ? 'Hermes now routes through Sluice.' : `Failed: ${result.error || 'see output'}`)
      setCommands(((result && result.routes) || []).map((route) => route.command.join(' ')))
    } catch (err) {
      setMessage(errorText(err))
    } finally {
      setBusy(false)
    }
  }

  const clearCache = async () => {
    setBusy(true)
    try {
      const res = await ctx.rest('/cache/clear', { method: 'POST', body: {} })
      setMessage(`Cleared ${res.sluice_rows || 0} cached entries.`)
    } finally {
      setBusy(false)
    }
  }

  return jsx(ScrollArea, {
    className: 'h-full',
    children: jsxs('div', {
      className: 'mx-auto flex flex-col text-xs text-(--ui-text-primary)',
      style: { maxWidth: '720px', margin: '0 auto', padding: '20px 24px', display: 'flex', flexDirection: 'column', gap: '16px' },
      children: [
        jsxs('div', {
          className: 'flex flex-wrap items-center justify-between gap-3',
          style: { display: 'flex', flexWrap: 'wrap', alignItems: 'center', justifyContent: 'space-between', gap: '12px' },
          children: [
            jsxs('div', {
              children: [
                jsx('div', { className: 'text-sm font-semibold text-(--ui-text-primary)', children: 'Sluice settings' }),
                jsx('div', { className: 'text-[11px] text-(--ui-text-tertiary)', children: 'Routing, ranking, browser extraction, and cache policies.' })
              ]
            }),
            jsxs('div', {
              className: 'flex items-center gap-2',
              style: { display: 'flex', alignItems: 'center', gap: '10px' },
              children: [
                message ? jsx('span', { className: 'text-[11px] text-(--ui-text-secondary)', children: message }) : null,
                jsx(Button, { size: 'xs', variant: 'default', onClick: () => void save(), children: busy ? 'Saving…' : 'Save settings' })
              ]
            })
          ]
        }),
        jsx(SettingsCard, {
          title: 'Hermes integration',
          subtitle: 'Point native web_search and web_extract through Sluice and disable Hermes outer cache.',
          children: [
            jsxs('div', {
              className: 'flex flex-wrap items-center gap-2',
              style: { display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: '8px' },
              children: [
                jsx(Button, { size: 'xs', variant: 'default', onClick: () => void applyRoutes(), children: 'Route Hermes through Sluice' }),
                jsx(Button, { size: 'xs', variant: 'outline', onClick: () => void showRoutes(), children: 'Show commands' }),
                jsx(Button, { size: 'xs', variant: 'outline', onClick: () => void clearCache(), children: 'Clear cache' })
              ]
            }),
            commands.length
              ? jsx('pre', {
                  className: 'whitespace-pre-wrap break-all rounded bg-(--ui-surface-inset) p-2 text-[11px] text-(--ui-text-secondary)',
                  style: { padding: '8px 10px', borderRadius: '6px' },
                  children: commands.join('\n')
                })
              : null
          ]
        }),
        jsx(SettingsCard, {
          title: 'Routing & sources',
          subtitle: 'Per-provider search modes & Gemini model are configured inline on the main Sluice page.',
          children: [
            jsx(Field, {
              label: meta('tier_order').label,
              value: values.tier_order || '',
              onChange: setValue('tier_order'),
              hint: meta('tier_order').description
            }),
            jsx(SettingSwitch, {
              label: meta('keyless_enabled').label,
              description: meta('keyless_enabled').description,
              checked: Boolean(values.keyless_enabled),
              onChange: (on) => setDraft((prev) => ({ ...prev, keyless_enabled: on }))
            }),
            jsx(Field, {
              label: meta('searxng_url').label,
              value: values.searxng_url || '',
              placeholder: 'http://127.0.0.1:8888',
              onChange: setValue('searxng_url'),
              hint: meta('searxng_url').description
            }),
            searxngError
              ? jsx('span', { className: 'text-[11px] text-destructive', children: `Stored URL refused: ${searxngError}` })
              : null
          ]
        }),
        jsx(SettingsCard, {
          title: 'Ranking & decision model',
          children: [
            jsx(SettingSwitch, {
              label: meta('adaptive_routing').label,
              description: meta('adaptive_routing').description,
              checked: Boolean(values.adaptive_routing),
              onChange: (on) => setDraft((prev) => ({ ...prev, adaptive_routing: on }))
            }),
            jsx(SettingSwitch, {
              label: meta('quality_routing').label,
              description: meta('quality_routing').description,
              checked: values.quality_routing !== false,
              onChange: (on) => setDraft((prev) => ({ ...prev, quality_routing: on }))
            }),
            jsx(SelectField, {
              label: meta('decision_model_provider').label,
              value: values.decision_model_provider || 'off',
              onChange: setValue('decision_model_provider'),
              hint: meta('decision_model_provider').description,
              options: [
                { value: 'off', label: 'off (local adaptive scorer only)' },
                { value: 'gemini', label: 'gemini (gemini-decision-2)' },
                { value: 'openrouter', label: 'openrouter (20+ models via one key)' },
                { value: 'fastino', label: 'fastino (GLiDE v1.3)' },
                { value: 'nace', label: 'nace (Drex Max v2)' },
                { value: 'subq', label: 'subq (SubQ Snap 1.3)' },
                { value: 'liquid', label: 'liquid (d1.3-ultra)' },
                { value: 'perplexity', label: 'perplexity (pplx-decider-latest)' },
                { value: 'nvidia', label: 'nvidia (nemotron-3.5-decision-8b)' },
                { value: 'typesafe', label: 'typesafe (jev-latest)' },
                { value: 'openai', label: 'openai (gpt-6-luna)' },
                { value: 'llamacpp', label: 'llamacpp (local /v1/systemone)' },
                { value: 'custom', label: 'custom (any /v1/systemone or /v1/decisions URL)' }
              ]
            }),
            values.decision_model_provider && values.decision_model_provider !== 'off'
              ? jsx(Field, {
                  label: meta('decision_model').label,
                  value: values.decision_model || '',
                  placeholder:
                    ({
                      gemini: 'gemini-decision-2',
                      openrouter: 'typesafe/jev-latest',
                      fastino: 'fastino/GLiDE',
                      nace: 'drex-max-v2',
                      subq: 'subq-snap-1.3',
                      liquid: 'd1.3-ultra',
                      perplexity: 'pplx-decider-latest',
                      nvidia: 'nvidia/nemotron-3.5-decision-8b',
                      typesafe: 'jev-latest',
                      openai: 'gpt-6-luna',
                      llamacpp: 'LiquidAI/d1-2B-GGUF',
                      custom: 'model-id (optional)'
                    })[values.decision_model_provider] || '',
                  onChange: setValue('decision_model'),
                  hint: meta('decision_model').description
                })
              : null,
            values.decision_model_provider === 'custom'
              ? jsx(Field, {
                  label: meta('decision_model_base_url').label,
                  value: values.decision_model_base_url || '',
                  placeholder: 'https://api.example.com/v1/systemone',
                  onChange: setValue('decision_model_base_url'),
                  hint: meta('decision_model_base_url').description
                })
              : null,
            values.decision_model_provider === 'custom'
              ? jsx(SelectField, {
                  label: meta('decision_model_format').label,
                  value: values.decision_model_format || 'auto',
                  onChange: setValue('decision_model_format'),
                  hint: meta('decision_model_format').description,
                  options: [
                    { value: 'auto', label: 'auto (detect from URL)' },
                    { value: 'systemone', label: 'systemone (state + questions map)' },
                    { value: 'openai', label: 'openai (input + questions list)' }
                  ]
                })
              : null,
            values.decision_model_provider === 'llamacpp'
              ? jsx(Field, {
                  label: meta('decision_local_url').label,
                  value: values.decision_local_url || '',
                  placeholder: 'http://127.0.0.1:9931',
                  onChange: setValue('decision_local_url'),
                  hint: meta('decision_local_url').description
                })
              : null,
            decisionLocalError
              ? jsx('span', { className: 'text-[11px] text-destructive', children: `Stored decision URL refused: ${decisionLocalError}` })
              : null,
            jsx(SelectField, {
              label: meta('reranker_mode').label,
              value: values.reranker_mode || 'local',
              onChange: setValue('reranker_mode'),
              hint: meta('reranker_mode').description,
              options: [
                { value: 'local', label: 'local (lexical BM25/RRF only)' },
                { value: 'decision', label: 'decision (pointwise ML decision model)' },
                { value: 'llamacpp', label: 'llamacpp (local cross-encoder GGUF)' },
                { value: 'off', label: 'off (raw provider order)' },
                { value: 'gemini', label: 'gemini (Gemini Flash, authority-aware)' },
                { value: 'gemini_choice', label: 'gemini_choice (Gemini Decisions document choice)' },
                { value: 'cohere', label: 'cohere (Cohere Rerank API)' },
                { value: 'jina', label: 'jina (Jina Rerank API)' },
                { value: 'ollama', label: 'ollama (local Ollama model)' }
              ]
            }),
            values.reranker_mode &&
            values.reranker_mode !== 'local' &&
            values.reranker_mode !== 'off'
              ? jsx(Field, {
                  label: meta('reranker_timeout_ms').label,
                  value: String(values.reranker_timeout_ms ?? 1500),
                  placeholder: '1500',
                  onChange: setValue('reranker_timeout_ms'),
                  hint: meta('reranker_timeout_ms').description
                })
              : null,
            values.reranker_mode &&
            values.reranker_mode !== 'local' &&
            values.reranker_mode !== 'off'
              ? jsx(SelectField, {
                  label: meta('reranker_fallback').label,
                  value: values.reranker_fallback || 'rrf',
                  onChange: setValue('reranker_fallback'),
                  hint: meta('reranker_fallback').description,
                  options: [
                    { value: 'rrf', label: 'rrf (reciprocal rank fusion)' },
                    { value: 'local', label: 'local (lexical BM25/RRF)' }
                  ]
                })
              : null,
            values.reranker_mode === 'gemini_choice'
              ? jsx(Field, {
                  label: meta('reranker_rrf_weight').label,
                  value: String(values.reranker_rrf_weight ?? 25),
                  placeholder: '25',
                  onChange: setValue('reranker_rrf_weight'),
                  hint: meta('reranker_rrf_weight').description
                })
              : null,
            values.reranker_mode === 'gemini' || values.reranker_mode === 'gemini_choice'
              ? jsx(SettingSwitch, {
                  label: meta('reranker_history').label,
                  description: meta('reranker_history').description,
                  checked: values.reranker_history !== false,
                  onChange: (on) => setDraft((prev) => ({ ...prev, reranker_history: on }))
                })
              : null,
            values.reranker_mode === 'gemini' || values.reranker_mode === 'gemini_choice'
              ? jsx(SettingSwitch, {
                  label: meta('extraction_probe').label,
                  description: meta('extraction_probe').description,
                  checked: values.extraction_probe === true,
                  onChange: (on) => setDraft((prev) => ({ ...prev, extraction_probe: on }))
                })
              : null,
            jsx(SelectField, {
              label: meta('search_fanout').label,
              value: String(values.search_fanout ?? 1),
              onChange: (val) => setValue('search_fanout')(Number(val)),
              hint: meta('search_fanout').description,
              options: [
                { value: '1', label: '1 — Sequential (free-first)' },
                { value: '2', label: '2 — Top-2 parallel RRF fusion' },
                { value: '3', label: '3 — Top-3 parallel RRF fusion' }
              ]
            }),
            values.reranker_mode === 'llamacpp'
              ? jsx(SelectField, {
                  label: 'Cross-encoder preset',
                  value: [
                    'ggml-org/Qwen3-Reranker-0.6B-Q8_0-GGUF',
                    'gpustack/bge-reranker-v2-m3-GGUF',
                    'ggml-org-dev/jina-reranker-v1-tiny-en-GGUF'
                  ].includes(values.reranker_llamacpp_model || '')
                    ? values.reranker_llamacpp_model
                    : '__custom__',
                  onChange: (val) => {
                    if (val !== '__custom__') setValue('reranker_llamacpp_model')(val)
                  },
                  options: [
                    { value: 'ggml-org/Qwen3-Reranker-0.6B-Q8_0-GGUF', label: 'Qwen3-Reranker-0.6B-Q8_0 (Best overall)' },
                    { value: 'gpustack/bge-reranker-v2-m3-GGUF', label: 'bge-reranker-v2-m3 (Multilingual 0.6B)' },
                    { value: 'ggml-org-dev/jina-reranker-v1-tiny-en-GGUF', label: 'jina-reranker-v1-tiny-en (Ultra-fast CPU)' },
                    { value: '__custom__', label: 'Custom Hugging Face GGUF…' }
                  ]
                })
              : null,
            values.reranker_mode === 'llamacpp'
              ? jsx(Field, {
                  label: meta('reranker_llamacpp_model').label,
                  value: values.reranker_llamacpp_model || '',
                  placeholder: 'ggml-org/Qwen3-Reranker-0.6B-Q8_0-GGUF',
                  onChange: setValue('reranker_llamacpp_model'),
                  hint: meta('reranker_llamacpp_model').description
                })
              : null,
            values.reranker_mode === 'llamacpp'
              ? jsx(Field, {
                  label: meta('reranker_llamacpp_url').label,
                  value: values.reranker_llamacpp_url || '',
                  placeholder: 'http://127.0.0.1:9932',
                  onChange: setValue('reranker_llamacpp_url'),
                  hint: meta('reranker_llamacpp_url').description
                })
              : null,
            llamacppRerankError
              ? jsx('span', { className: 'text-[11px] text-destructive', children: `Stored llama.cpp URL refused: ${llamacppRerankError}` })
              : null,
            values.reranker_mode &&
            values.reranker_mode !== 'local' &&
            values.reranker_mode !== 'decision' &&
            values.reranker_mode !== 'gemini_choice' &&
            values.reranker_mode !== 'off' &&
            values.reranker_mode !== 'llamacpp'
              ? jsx(Field, {
                  label: meta('reranker_model').label,
                  value: values.reranker_model || '',
                  onChange: setValue('reranker_model'),
                  hint: meta('reranker_model').description
                })
              : null,
            values.reranker_mode === 'ollama'
              ? jsx(Field, {
                  label: meta('reranker_ollama_url').label,
                  value: values.reranker_ollama_url || '',
                  onChange: setValue('reranker_ollama_url'),
                  hint: meta('reranker_ollama_url').description
                })
              : null,
            ollamaError
              ? jsx('span', { className: 'text-[11px] text-destructive', children: `Stored Ollama URL refused: ${ollamaError}` })
              : null
          ]
        }),
        jsx(SettingsCard, {
          title: 'Extraction & browser',
          children: [
            jsx(SettingSwitch, {
              label: meta('repo_fast_path').label,
              description: meta('repo_fast_path').description,
              checked: Boolean(values.repo_fast_path),
              onChange: (on) => setDraft((prev) => ({ ...prev, repo_fast_path: on }))
            }),
            jsx(Field, {
              label: meta('cdp_url').label,
              value: values.cdp_url || '',
              placeholder: 'http://127.0.0.1:9222',
              onChange: setValue('cdp_url'),
              hint: `${meta('cdp_url').description} Start Chrome with --remote-debugging-port=9222 to attach locally.`
            }),
            cdpError
              ? jsx('span', { className: 'text-[11px] text-destructive', children: `Stored CDP URL refused: ${cdpError}` })
              : null,
            jsx(SettingSwitch, {
              label: meta('vendor_extract_fallback').label,
              description: meta('vendor_extract_fallback').description,
              checked: Boolean(values.vendor_extract_fallback),
              onChange: (on) => setDraft((prev) => ({ ...prev, vendor_extract_fallback: on }))
            }),
            jsx(SettingSwitch, {
              label: meta('handoffs_enabled').label,
              description: meta('handoffs_enabled').description,
              checked: Boolean(values.handoffs_enabled),
              onChange: (on) => setDraft((prev) => ({ ...prev, handoffs_enabled: on }))
            }),
            jsx(Field, {
              label: meta('allowed_domains').label,
              value: values.allowed_domains || '',
              placeholder: 'github.com, *.python.org',
              onChange: setValue('allowed_domains'),
              hint: meta('allowed_domains').description
            }),
            jsx(Field, {
              label: meta('blocked_domains').label,
              value: values.blocked_domains || '',
              placeholder: 'example.com',
              onChange: setValue('blocked_domains'),
              hint: meta('blocked_domains').description
            })
          ]
        }),
        jsxs('div', {
          className: 'rounded-md border border-(--ui-stroke-secondary)',
          style: { borderRadius: '8px' },
          children: [
            jsxs('button', {
              type: 'button',
              className: 'flex w-full items-center gap-2 text-left font-medium text-(--ui-text-secondary)',
              style: { display: 'flex', width: '100%', alignItems: 'center', gap: '8px', padding: '12px 18px' },
              onClick: () => setShowAdvanced((v) => !v),
              children: [
                jsx('span', { children: showAdvanced ? '▾' : '▸' }),
                jsx('span', { children: 'Advanced: Timeouts, Cache & Circuits' })
              ]
            }),
            showAdvanced
              ? jsx('div', {
                  className: 'grid grid-cols-2 gap-3 border-t border-(--ui-stroke-secondary)',
                  style: { display: 'grid', gridTemplateColumns: 'repeat(2, minmax(0, 1fr))', gap: '14px', padding: '16px 18px' },
                  children: NUMERIC_KEYS_ORDERED.map((key) =>
                    jsx(
                      Field,
                      {
                        label: meta(key).label,
                        value: String(values[key] ?? ''),
                        onChange: setValue(key),
                        hint: meta(key).description
                      },
                      key
                    )
                  )
                })
              : null
          ]
        }),
        jsxs('div', {
          className: 'flex flex-wrap items-center justify-between gap-2 pt-1',
          style: { display: 'flex', flexWrap: 'wrap', alignItems: 'center', justifyContent: 'space-between', gap: '8px', paddingTop: '4px' },
          children: [
            jsxs('div', {
              className: 'flex items-center gap-2',
              style: { display: 'flex', alignItems: 'center', gap: '10px' },
              children: [
                jsx(Button, { size: 'xs', variant: 'default', onClick: () => void save(), children: busy ? 'Saving…' : 'Save settings' }),
                message ? jsx('span', { className: 'text-[11px] text-(--ui-text-secondary)', children: message }) : null
              ]
            }),
            jsx('span', {
              className: 'text-[11px] text-(--ui-text-tertiary)',
              children: 'Browser identity is your own: turn on browser.use_real_profile in Settings ▸ Browser if needed.'
            })
          ]
        })
      ]
    })
  })
}

export default {
  id: 'sluice-search',
  name: 'Sluice',
  register(ctx) {
    ctx.register({
      id: 'nav',
      area: SIDEBAR_NAV_AREA,
      order: 85,
      data: { codicon: 'globe', label: 'Sluice', path: '/sluice' }
    })

    ctx.register({
      id: 'page',
      area: ROUTES_AREA,
      data: { path: '/sluice' },
      render: () => jsx(SluicePage, { ctx })
    })

    if (typeof ctx.registerSettingsPage === 'function') {
      ctx.registerSettingsPage({
        id: 'settings',
        title: 'Sluice',
        icon: 'settings-gear',
        order: 40,
        render: () => jsx(SettingsPage, { ctx })
      })
    }

    const notify = (message) => {
      try {
        host.notify({ kind: 'info', message })
      } catch (err) {
        /* a failed toast must never break the action */
      }
    }

    ctx.registerMany([
      {
        id: 'probe',
        area: PALETTE_AREA,
        data: {
          id: 'sluice-search.probe',
          label: 'Sluice: probe backends',
          keywords: ['sluice', 'probe', 'backend', 'health'],
          run: async () => {
            const result = await ctx.rest('/probe', { method: 'POST', body: {} })
            const ok = ((result && result.results) || []).filter((item) => item.ok).length
            notify(`Sluice probe: ${ok}/${(result && result.probed) || 0} answered`)
          }
        }
      },
      {
        id: 'test',
        area: PALETTE_AREA,
        data: {
          id: 'sluice-search.test',
          label: 'Sluice: test query',
          keywords: ['sluice', 'test', 'query', 'search'],
          run: async () => {
            const result = await ctx.rest('/test', { method: 'POST', body: { query: 'sluice smoke test' } })
            notify(
              result.ok
                ? `Sluice: ${result.backend} (${result.tier}) in ${Math.round(result.latency_ms || 0)} ms`
                : `Sluice test failed: ${result.error || 'no backend answered'}`
            )
          }
        }
      },
      {
        id: 'clear-cache',
        area: PALETTE_AREA,
        data: {
          id: 'sluice-search.cache.clear',
          label: 'Sluice: clear cache',
          keywords: ['sluice', 'cache', 'clear'],
          run: async () => {
            const result = await ctx.rest('/cache/clear', { method: 'POST', body: {} })
            notify(`Sluice cache cleared: ${result.sluice_rows} row(s)`)
          }
        }
      }
    ])
  }
}
