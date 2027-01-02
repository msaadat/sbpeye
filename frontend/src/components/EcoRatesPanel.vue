<script setup lang="ts">
/** The current rates: the policy rate and its history on the band, the figures people follow in
    tiles, then the rest by kind. Every figure opens its own history. */
import { computed, onMounted, ref } from 'vue'
import Button from 'primevue/button'

import AuctionChart, { type AuctionYield } from '@/components/AuctionChart.vue'
import EcoHistoryDialog from '@/components/EcoHistoryDialog.vue'
import SparkChart from '@/components/SparkChart.vue'
import { getEcoHistory, getEcoIndicators, type EcoHistory, type EcoIndicator } from '@/lib/api'
import { inForce, type Point } from '@/lib/chartLines'
import { formatLongDate, formatMonth } from '@/lib/formatDate'
import { formatDay } from '@/views/admin/adminFormat'

defineProps<{ refreshing?: boolean }>()
const emit = defineEmits<{ refresh: [] }>()

const items = ref<EcoIndicator[]>([])
const histories = ref<Record<string, EcoHistory>>({})
const loaded = ref(false)
const failed = ref('')
const dialog = ref<InstanceType<typeof EcoHistoryDialog> | null>(null)

const byId = computed(() => new Map(items.value.map((item) => [item.id, item])))
const show = (item: EcoIndicator, years?: number) => void dialog.value?.show(item, years)

/* ---------------------------------------------------------------------- figures */

const decimals = (value: number, digits: number, least = 0) =>
  value.toLocaleString(undefined, { maximumFractionDigits: digits, minimumFractionDigits: least })

const isPercent = (item: EcoIndicator) => Boolean(item.unit?.startsWith('%') || item.unit === 'Percent')
/** SBP gives both in millions: "27,774.1 USD million" is $27.77 bn. */
const isDollars = (item: EcoIndicator) => /^(USD million|Million USD)$/i.test(item.unit ?? '')

function dollars(value: number): string {
  const size = Math.abs(value)
  const text = size >= 1000 ? `$${decimals(size / 1000, 2, 2)} bn` : `$${decimals(size, 0)} m`
  return value < 0 ? `−${text}` : text
}

function figure(item: EcoIndicator): string {
  if (item.value === null) return item.value_text ?? ''
  if (isDollars(item)) return dollars(item.value)
  // EasyData's own figures run to eight decimals.
  const text = decimals(item.value, item.category === 'EasyData' ? 2 : 4)
  return isPercent(item) ? `${text}%` : text
}

/** A monthly figure is dated the last day of its month, which is not the day it is from. */
function dated(item: EcoIndicator): string {
  if (!item.as_of) return ''
  return /_M\./.test(item.id) ? formatMonth(item.as_of) : formatDay(item.as_of)
}

/* ---------------------------------------------------------------------- the band */

const policy = computed(() => byId.value.get('policy_rate'))
const corridor = computed(() => [
  { id: 'reverse_repo_ceiling', label: 'Corridor ceiling' },
  { id: 'repo_floor', label: 'Corridor floor' },
  { id: 'overnight_repo', label: 'Overnight repo' },
].flatMap(({ id, label }) => {
  const item = byId.value.get(id)
  return item ? [{ item, label }] : []
}))

const policyLine = computed<Point[]>(() => {
  const history = histories.value.policy_rate
  if (!policy.value || !history?.points.length) return []
  const last = history.points[history.points.length - 1][0]
  return inForce(history.points, history.points[0][0], history.known_until ?? last).levels
})

/** "Raised from 11.5% on 26 October 2026", unless the history has not caught up with the rate. */
const policyChange = computed(() => {
  const points = histories.value.policy_rate?.points ?? []
  const now = policy.value?.value
  if (!points.length || now === null || now === undefined || points[points.length - 1][1] !== now) return ''
  let at = points.length - 1
  while (at > 0 && points[at - 1][1] === now) at -= 1
  if (!at) return ''
  const before = points[at - 1][1]
  return `${now > before ? 'Raised' : 'Cut'} from ${decimals(before, 2)}% on ${formatLongDate(`${points[at][0]}T00:00`)}`
})

const year = (day: string) => day.slice(0, 4)

/** The highest it has been, named over the chart. Nothing when it is there now. */
const peak = computed(() => {
  const points = policyLine.value
  if (points.length < 3) return null
  const top = Math.max(...points.map(([, value]) => value))
  const from = points.findIndex(([, value]) => value === top)
  let to = from
  while (to < points.length - 1 && points[to][1] === top) to += 1
  if (to === points.length - 1) return null
  const [first, last] = [Date.parse(points[0][0]), Date.parse(points[points.length - 1][0])]
  const middle = (Date.parse(points[from][0]) + Date.parse(points[to][0])) / 2
  const [began, ended] = [year(points[from][0]), year(points[to][0])]
  return {
    left: `${((middle - first) / (last - first)) * 100}%`,
    text: `${decimals(top, 2)}%, the ${began}${ended === began ? '' : `–${ended.slice(2)}`} peak`,
  }
})

/* ---------------------------------------------------------------------- the tiles */

interface TileSpec {
  title: string
  /** The figure, by the first of these held. */
  value: string[]
  /** The line under it, where another series of the same measure goes back further. */
  line?: string
  note?: string
  bars?: boolean
  text?: (value: number) => string
}

const TILES: TileSpec[] = [
  { title: 'Inflation', value: ['TS_GP_PT_CPI_M.P00011516'], text: (value) => `${decimals(value, 1, 1)}%` },
  { title: 'KIBOR, 6 months', value: ['kibor_6m_offer'], text: (value) => `${decimals(value, 2, 2)}%` },
  {
    title: 'US dollar',
    value: ['usd_pkr_m2m', 'TS_GP_ER_FAERPKR_M.E00220'],
    line: 'TS_GP_ER_FAERPKR_M.E00220',
    note: 'monthly average',
    text: (value) => `Rs ${decimals(value, 2, 2)}`,
  },
  { title: 'Remittances', value: ['TS_GP_BOP_WR_M.WR0340'], bars: true },
]
const TILE_YEARS = 7
const BAR_MONTHS = 24
/** Fewer than this is not yet a shape. */
const LEAST_POINTS = 8

const tileSources = computed(() => TILES.flatMap((spec) => {
  const item = spec.value.map((id) => byId.value.get(id)).find(Boolean)
  return item ? [{ spec, item, source: byId.value.get(spec.line ?? '') ?? item }] : []
}))

/** The last value of each month, which is as much as a tile can show of a daily rate. */
function monthly(points: Point[]): Point[] {
  const last = new Map<string, Point>()
  for (const point of points) last.set(point[0].slice(0, 7), point)
  return [...last.values()]
}

const tiles = computed(() => tileSources.value.map(({ spec, item, source }) => {
  const all = histories.value[source.id]?.points ?? []
  const end = all[all.length - 1]?.[0] ?? ''
  const since = `${Number(year(end)) - TILE_YEARS}-01-01`
  const points = spec.bars ? all.slice(-BAR_MONTHS) : monthly(all.filter(([day]) => day >= since))
  const [from, to] = [points[0]?.[0], points[points.length - 1]?.[0]]
  return {
    title: spec.title,
    item,
    source,
    bars: spec.bars,
    value: item.value !== null && spec.text ? spec.text(item.value) : figure(item),
    points: points.length >= LEAST_POINTS ? points : [],
    from: from && (spec.bars ? formatMonth(from) : year(from)),
    to: to && (spec.bars ? formatMonth(to) : year(to)),
    note: source === item ? '' : spec.note,
  }
}))

/* ---------------------------------------------------------------------- the rest */

const auctions = computed(() => items.value.filter((item) => item.category === 'Auction cut-offs'))
const yields = computed<Array<AuctionYield & { day: string | null }>>(() => auctions.value.flatMap((item) => {
  const found = /^(mtb|pib_fixed)_(\d+)([my])$/.exec(item.id)
  if (!found || item.value === null) return []
  return [{ tenor: `${found[2]}${found[3]}`, name: item.name, value: item.value, kind: found[1] === 'mtb' ? 'bill' as const : 'bond' as const, day: item.as_of }]
}))
const auctionLegend = computed(() => ([['bill', 'Treasury bills'], ['bond', 'Fixed-rate bonds']] as const).flatMap(([kind, label], index) => {
  const day = yields.value.find((row) => row.kind === kind)?.day
  return yields.value.some((row) => row.kind === kind) ? [{ label, day: day ? formatDay(day) : '', color: `var(--sbp-chart-${index + 1})` }] : []
}))

const reserves = computed(() => {
  const [total, sbp, banks] = ['reserves_total', 'reserves_sbp', 'reserves_banks'].map((id) => byId.value.get(id))
  return total && sbp && banks && sbp.value !== null && banks.value !== null ? { total, sbp, banks } : null
})

const kibor = computed(() => {
  const rows = new Map<number, { bid?: EcoIndicator; offer?: EcoIndicator }>()
  for (const item of items.value) {
    const found = /^kibor_(\d+)m_(bid|offer)$/.exec(item.id)
    if (!found) continue
    const months = Number(found[1])
    rows.set(months, { ...rows.get(months), [found[2]]: item })
  }
  return [...rows].sort(([a], [b]) => a - b).map(([months, row]) => ({ months, sides: [row.bid, row.offer] }))
})

const exchange = computed(() => items.value.filter((item) => item.category === 'Exchange rate'))

/** Whatever has no place of its own above, so a rate SBP adds is never left out. */
const others = computed(() => {
  const placed = new Set<string>([
    ...['policy_rate', ...corridor.value.map(({ item }) => item.id)],
    ...tileSources.value.map(({ source }) => source.id),
    ...(reserves.value ? Object.values(reserves.value).map((item) => item.id) : []),
    ...kibor.value.flatMap(({ sides }) => sides.flatMap((item) => (item ? [item.id] : []))),
    ...[...auctions.value, ...exchange.value].map((item) => item.id),
  ])
  return items.value.filter((item) => !placed.has(item.id))
})

const lists = computed(() => [
  { title: 'Rupees per US dollar', rows: exchange.value },
  { title: 'Other indicators', rows: others.value },
].filter(({ rows }) => rows.length).map(({ title, rows }) => {
  const days = new Set(rows.map(dated))
  return { title, rows, day: days.size === 1 ? [...days][0] : '' }
}))

/** The title above says the kind, so a row need not repeat it. */
function short(item: EcoIndicator): string {
  const text = item.name
    .replace(/^USD\/PKR exchange rate, (?=mark|weighted)/, '')
    .replace(/, cut-off (yield|rental rate or price)$/, '')
  return text.charAt(0).toUpperCase() + text.slice(1)
}

const stale = computed(() => items.value.some((item) => item.stale_note))

/* ---------------------------------------------------------------------- loading */

async function load(): Promise<void> {
  failed.value = ''
  try {
    items.value = await getEcoIndicators()
  } catch (error) {
    failed.value = (error as Error).message
    return
  } finally {
    loaded.value = true
  }
  const wanted = new Set([...(policy.value ? ['policy_rate'] : []), ...tileSources.value.map(({ source }) => source.id)])
  // One that cannot be read leaves its figure without a line; it does not hold up the others.
  await Promise.all([...wanted].map(async (id) => {
    try {
      const history = await getEcoHistory(id)
      histories.value = { ...histories.value, [id]: history }
    } catch { /* the figure stays */ }
  }))
}

onMounted(load)
defineExpose({ load })
</script>

<template>
  <header class="band" :class="{ 'has-line': policyLine.length > 2 }">
    <div class="band-figures">
      <div v-if="policy" class="policy">
        <h1>SBP policy rate</h1>
        <button type="button" title="History of the policy rate" @click="show(policy, 0)"><strong>{{ figure(policy) }}</strong></button>
        <p v-if="policyChange">{{ policyChange }}</p>
      </div>
      <h1 v-else>Economic data</h1>
      <div class="band-side">
        <button v-for="{ item, label } in corridor" :key="item.id" type="button" :title="`History of ${item.name}`" @click="show(item)">
          <strong>{{ figure(item) }}</strong>
          <span>{{ label }}</span>
        </button>
        <Button label="Refresh" icon="pi pi-refresh" text class="refresh" :loading="refreshing" @click="emit('refresh')" />
      </div>
    </div>
    <div v-if="policyLine.length > 2" class="band-line">
      <span v-if="peak" class="peak" :style="{ '--at': peak.left }">{{ peak.text }}</span>
      <SparkChart
        :points="policyLine"
        holds
        band
        unit="%"
        height="8rem"
        :label="`SBP policy rate from ${formatDay(policyLine[0][0])} to ${formatDay(policyLine[policyLine.length - 1][0])}. Left and right arrows move between changes.`"
      />
      <span class="from">{{ year(policyLine[0][0]) }}</span>
      <span class="to">{{ year(policyLine[policyLine.length - 1][0]) }}</span>
    </div>
  </header>

  <p v-if="failed" class="notice">
    Current rates could not be loaded. {{ failed }} <Button label="Try again" size="small" text @click="load" />
  </p>
  <p v-else-if="!loaded" class="notice">Loading current rates…</p>

  <section v-else-if="items.length" class="rates" aria-label="Current rates">
    <p v-if="stale" class="stale"><i class="pi pi-exclamation-triangle" /> Some rates may be out of date: SBP has not been read for over two days.</p>

    <div v-if="tiles.length" class="tiles">
      <button v-for="tile in tiles" :key="tile.title" type="button" class="paper tile" :title="`History of ${tile.source.name}`" @click="show(tile.source, tile.bars ? 1 : 5)">
        <span class="tile-head"><b>{{ tile.title }}</b><span>{{ dated(tile.item) }}</span></span>
        <strong class="figure">{{ tile.value }}</strong>
        <span v-if="tile.points.length" class="tile-line">
          <SparkChart :points="tile.points" :kind="tile.bars ? 'bar' : 'line'" height="3.5rem" :label="tile.title" decorative />
          <span class="tile-ends"><span>{{ tile.from }}</span><span v-if="tile.note">{{ tile.note }}</span><span>{{ tile.to }}</span></span>
        </span>
      </button>
    </div>

    <div class="row">
      <section v-if="auctions.length" class="paper wide">
        <header>
          <h2>Latest auction yields, % a year</h2>
          <ul class="legend">
            <li v-for="row in auctionLegend" :key="row.label"><i :style="{ background: row.color }" />{{ row.label }}<span v-if="row.day">, {{ row.day }}</span></li>
          </ul>
        </header>
        <AuctionChart v-if="yields.length > 1" :yields="yields" />
        <details :open="yields.length < 2">
          <summary>All auction results</summary>
          <ul class="list">
            <li v-for="item in auctions" :key="item.id">
              <button type="button" :title="`History of ${item.name}`" @click="show(item)">
                <span>{{ short(item) }}<small>{{ dated(item) || 'No date given' }}</small></span>
                <b :class="{ words: item.value === null }">{{ figure(item) }}</b>
              </button>
            </li>
          </ul>
        </details>
      </section>

      <section v-if="reserves" class="paper reserves">
        <h2>Foreign exchange reserves</h2>
        <button type="button" :title="`History of ${reserves.total.name}`" @click="show(reserves.total)">
          <strong class="figure">{{ figure(reserves.total) }}</strong>
        </button>
        <div class="split" aria-hidden="true">
          <i :style="{ flexGrow: reserves.sbp.value ?? 0 }" /><i :style="{ flexGrow: reserves.banks.value ?? 0 }" />
        </div>
        <div class="holders">
          <button v-for="[item, label] in ([[reserves.sbp, 'Held by SBP'], [reserves.banks, 'Held by banks']] as const)" :key="label" type="button" :title="`History of ${item.name}`" @click="show(item)">
            <b>{{ figure(item) }}</b><span>{{ label }}</span>
          </button>
        </div>
        <p>{{ dated(reserves.total) }}</p>
      </section>
    </div>

    <div class="row">
      <section v-if="kibor.length" class="paper">
        <table>
          <thead><tr><th scope="col">KIBOR</th><th scope="col">Bid</th><th scope="col">Offer</th></tr></thead>
          <tbody>
            <tr v-for="row in kibor" :key="row.months">
              <th scope="row">{{ row.months }} months</th>
              <td v-for="(item, side) in row.sides" :key="side">
                <button v-if="item" type="button" :title="`History of ${item.name}`" @click="show(item)">{{ item.value === null ? item.value_text : decimals(item.value, 4, 2) }}</button>
              </td>
            </tr>
          </tbody>
        </table>
        <p v-if="kibor[0].sides[1]">% a year, {{ dated(kibor[0].sides[1]) }}</p>
      </section>

      <section v-for="list in lists" :key="list.title" class="paper">
        <header><h2>{{ list.title }}</h2><span>{{ list.day }}</span></header>
        <ul class="list">
          <li v-for="item in list.rows" :key="item.id">
            <button type="button" :title="`History of ${item.name}`" @click="show(item)">
              <span>{{ short(item) }}<small v-if="!list.day">{{ dated(item) || 'No date given' }}</small></span>
              <b :class="{ words: item.value === null }">{{ figure(item) }}</b>
            </button>
          </li>
        </ul>
      </section>
    </div>
  </section>

  <EcoHistoryDialog ref="dialog" />
</template>

<style scoped>
button {
  color: inherit;
  font: inherit;
  text-align: left;
}

button:where(:not(.refresh, .tile)) {
  padding: 0;
  border: 0;
  background: none;
  cursor: pointer;
}

h1,
h2 {
  margin: 0;
  font-size: var(--sbp-fs-body);
  font-weight: 600;
  line-height: 1.4;
}

button:focus-visible {
  outline: 2px solid var(--sbp-green-text);
  outline-offset: 3px;
  border-radius: 0.25rem;
}

/* ---- Band ---- */
.band {
  padding: 1.35rem 1.75rem;
  color: #fff;
  background: var(--sbp-rail);
}

.band.has-line {
  padding-bottom: 0;
}

.band button:focus-visible,
.band :deep(canvas:focus-visible) {
  outline-color: #e8bf63;
}

.band :deep(canvas:focus-visible) {
  outline-offset: -3px;
}

.band-figures,
.band-side {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-start;
}

.band-figures {
  justify-content: space-between;
  gap: 0.75rem 3rem;
}

.band-side {
  gap: 0.5rem 2rem;
}

.band-figures button:not(.refresh) > * {
  display: block;
}

.policy p,
.band-side button:not(.refresh) > span {
  margin: 0;
  color: var(--sbp-rail-text);
  font-size: var(--sbp-fs-meta);
}

.band-side button:not(.refresh):hover > span {
  text-decoration: underline;
  text-underline-offset: 0.18em;
}

.policy strong {
  font-family: var(--sbp-font-serif);
  font-size: 3.25rem;
  font-weight: 600;
  line-height: 1.1;
}

.band-side strong {
  font-size: var(--sbp-fs-title);
  font-weight: 600;
}

.refresh.p-button.p-button-text {
  color: var(--sbp-rail-text);
}

.refresh.p-button.p-button-text:not(:disabled):hover {
  color: #fff;
  background: rgb(255 255 255 / 0.1);
}

.band-line {
  position: relative;
  margin: 1.5rem -1.75rem 0;
}

.band-line > span {
  position: absolute;
  z-index: 1;
  color: #fff;
  font-size: var(--sbp-fs-meta);
  pointer-events: none;
}

.band-line .peak {
  top: -1.1rem;
  left: clamp(6rem, var(--at), calc(100% - 6rem));
  transform: translateX(-50%);
  white-space: nowrap;
}

.band-line .from,
.band-line .to {
  bottom: 0.5rem;
}

.band-line .from {
  left: 1.75rem;
}

.band-line .to {
  right: 1.75rem;
}

/* ---- Papers ---- */
.rates,
.notice {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 1rem;
  padding: 1.25rem 1.75rem 0;
}

.notice {
  display: block;
  margin: 0;
  color: var(--sbp-muted);
}

.stale {
  margin: 0;
  color: var(--sbp-warning);
  font-size: var(--sbp-fs-sm);
}

.paper {
  padding: 1.1rem 1.25rem;
  border-radius: 0.75rem;
  background: var(--sbp-surface);
  box-shadow: var(--sbp-shadow-paper);
}

.figure {
  display: block;
  font-family: var(--sbp-font-serif);
  font-size: 1.75rem;
  font-weight: 600;
  line-height: 1.3;
}

.tiles {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(14rem, 1fr));
  gap: 1rem;
}

.tile {
  border: 0;
  cursor: pointer;
  display: flex;
  flex-direction: column;
  min-width: 0;
  padding: 1rem 1.15rem 0.75rem;
  background: var(--sbp-surface);
}

.tile:hover .tile-head b {
  text-decoration: underline;
  text-underline-offset: 0.18em;
}

.tile-head,
.tile-ends {
  display: flex;
  justify-content: space-between;
  gap: 0.5rem;
}

.tile b {
  font-weight: 600;
}

.tile-head > span,
.tile-ends,
.paper > p,
.paper header > span,
.legend,
.holders span,
.list small {
  color: var(--sbp-muted);
  font-size: var(--sbp-fs-meta);
}

.tile-line {
  display: block;
  margin-top: auto;
  padding-top: 0.6rem;
}

.tile-ends {
  padding-top: 0.25rem;
}

.row {
  display: flex;
  flex-wrap: wrap;
  gap: 1rem;
}

/* A card beside the full list of auctions would be stretched to the length of it. */
.row:has(details[open]) {
  align-items: flex-start;
}

.row > .paper {
  flex: 1 1 19rem;
  min-width: 0;
}

.row > .paper.wide {
  flex: 3 1 30rem;
}

.row > .paper.reserves {
  flex: 2 1 18rem;
}

.paper > p {
  margin: 0.6rem 0 0;
}

.paper header {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  justify-content: space-between;
  gap: 0.25rem 1rem;
  padding-bottom: 0.4rem;
}

.legend {
  display: flex;
  flex-wrap: wrap;
  gap: 0.15rem 1rem;
  margin: 0;
  padding: 0;
  list-style: none;
}

.legend i {
  display: inline-block;
  width: 0.6rem;
  height: 0.6rem;
  margin-right: 0.4rem;
  border-radius: 50%;
}

summary {
  width: fit-content;
  color: var(--sbp-green-text);
  font-size: var(--sbp-fs-sm);
  cursor: pointer;
}

details .list {
  margin-top: 0.5rem;
  columns: 20rem;
  column-gap: 2rem;
}

.list {
  margin: 0;
  padding: 0;
  list-style: none;
}

.list li {
  break-inside: avoid;
  border-top: 1px solid var(--sbp-border);
}

.list button {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 1rem;
  width: 100%;
  padding: 0.5rem 0;
  font-size: var(--sbp-fs-sm);
  line-height: 1.4;
}

.list small {
  display: block;
}

.list b {
  flex: none;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}

.list b.words {
  color: var(--sbp-muted);
  font-weight: 400;
}

.list button:hover > span,
td button:hover,
.holders button:hover span {
  text-decoration: underline;
  text-underline-offset: 0.18em;
}

.list button:hover small {
  display: block;
}

.split {
  display: flex;
  gap: 2px;
  height: 1.35rem;
  margin: 0.75rem 0;
  border-radius: 0.3rem;
  overflow: hidden;
}

.split i {
  flex: 1 1 0;
  background: var(--sbp-chart-1);
}

.split i + i {
  background: var(--sbp-chart-2);
}

.holders {
  display: flex;
  justify-content: space-between;
  gap: 1rem;
}

.holders button > * {
  display: block;
}

.holders b {
  font-weight: 600;
}

.holders button + button {
  text-align: right;
}

table {
  width: 100%;
  border-collapse: collapse;
  font-variant-numeric: tabular-nums;
}

th {
  font-weight: 400;
  text-align: left;
}

thead th {
  padding-bottom: 0.5rem;
  font-weight: 600;
}

thead th + th {
  color: var(--sbp-muted);
  font-size: var(--sbp-fs-meta);
  font-weight: 400;
  text-align: right;
}

tbody :is(th, td) {
  border-top: 1px solid var(--sbp-border);
}

td {
  text-align: right;
}

td button {
  padding-block: 0.5rem;
}

td:last-child button {
  font-weight: 600;
}

/* Four do not fit here, and three would leave the last one on its own. */
@media (max-width: 1100px) {
  .tiles {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}

@media (max-width: 960px) {
  .band,
  .rates,
  .notice {
    padding-inline: 1rem;
  }

  .band-line {
    margin-inline: -1rem;
  }

  .band-line .from {
    left: 1rem;
  }

  .band-line .to {
    right: 1rem;
  }
}

@media (max-width: 768px) {
  .band {
    position: relative;
  }

  .band-side {
    gap: 0.5rem 1.25rem;
  }

  .band-side button,
  .reserves button {
    min-height: 2.75rem;
  }

  .refresh {
    position: absolute;
    top: 1rem;
    right: 0.5rem;
  }

  .tiles {
    gap: 0.75rem;
  }

  .tile {
    padding: 0.85rem 0.9rem 0.65rem;
  }

  .tile-head {
    display: grid;
    gap: 0;
  }

  .figure {
    font-size: 1.5rem;
  }

  /* No room between the years for it; the chart it opens says so. */
  .tile-ends > span:nth-child(2):not(:last-child) {
    display: none;
  }

  .list button,
  td button,
  summary {
    min-height: 2.75rem;
    align-items: center;
  }

  td button {
    min-width: 2.75rem;
    text-align: right;
  }

  summary {
    line-height: 2.75rem;
  }
}

@media (forced-colors: active) {
  .split i,
  .legend i {
    forced-color-adjust: none;
  }
}
</style>
