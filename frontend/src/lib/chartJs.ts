/** Chart.js, loaded when the first chart is drawn, and how a chart looks here. */
import type { Chart, FontSpec } from 'chart.js'

let loading: Promise<typeof Chart> | null = null

/** Register here what a new kind of chart needs. */
export function loadChartJs(): Promise<typeof Chart> {
  loading ??= import('chart.js').then((mod) => {
    mod.Chart.register(
      mod.LineController, mod.LineElement, mod.PointElement, mod.BarController, mod.BarElement,
      mod.PieController, mod.ArcElement, mod.ScatterController, mod.CategoryScale, mod.LinearScale, mod.Tooltip, mod.Filler,
    )
    return mod.Chart
  }).catch((error) => {
    // So that the next chart tries again.
    loading = null
    throw error
  })
  return loading
}

/** The page's colours and type, which a canvas cannot inherit. */
export interface ChartTheme {
  color: (token: string) => string
  font: Partial<FontSpec>
}

export function chartTheme(element: Element): ChartTheme {
  const style = getComputedStyle(element)
  return {
    color: (token) => style.getPropertyValue(token).trim(),
    font: { family: style.fontFamily, size: 12 },
  }
}

/** The fixed order of `styles.css`, which is what keeps neighbouring colours apart. */
export const chartColor = (index: number) => `--sbp-chart-${index + 1}`

export const tooltipStyle = ({ color, font }: ChartTheme) => ({
  backgroundColor: color('--sbp-surface'),
  borderColor: color('--sbp-border'),
  borderWidth: 1,
  titleColor: color('--sbp-muted'),
  bodyColor: color('--sbp-text'),
  footerColor: color('--sbp-muted'),
  titleFont: { ...font, weight: 'normal' as const },
  bodyFont: { ...font, size: 13 },
  footerFont: { ...font, weight: 'normal' as const },
  padding: 10,
  boxWidth: 8,
  boxHeight: 8,
  boxPadding: 6,
  multiKeyBackground: 'transparent',
})
