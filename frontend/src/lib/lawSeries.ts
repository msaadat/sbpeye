import type { LawSummary } from '@/lib/api'

const TYPE_ORDER = ['law', 'regulation', 'guideline']

export function byAuthority(a: string, b: string): number {
  const ai = TYPE_ORDER.indexOf(a)
  const bi = TYPE_ORDER.indexOf(b)
  return (ai < 0 ? 99 : ai) - (bi < 0 ? 99 : bi)
}

/**
 * Topic series — authored here, because nothing in the data supports them.
 *
 * SBP lists its rulebook flat, and every candidate grouping key is empty or useless:
 * `page_slug` is null for 68 of the 75 top-level documents (only containers have one),
 * every `source_url` is the same `/assets/documents/laws_regulations/` directory, and
 * `tags`/`summary` have never been generated. So the relationship has to be stated.
 *
 * It is stated by hand rather than inferred, because inference fails on exactly the
 * cases that matter. A shared-title-prefix rule finds "Prudential Regulations for …"
 * but misses both of its FAQs — SBP named them backwards ("FAQs - Prudential
 * Regulations for SME Financing") — and finds the two "AML/CFT/CPF Regulations - …"
 * satellites while missing their head document, which is titled "Anti-Money
 * Laundering, Combating the Financing of Terrorism & …". A keyword rule does worse:
 * 15 of 75 titles match two topics and 15 match none.
 *
 * Keyed on `display_title`, not `title`, so a document does not silently fall out of
 * its series when SBP bumps a version suffix — the suffix is already split off
 * server-side. Order within a series is authored, not alphabetical: the head document
 * leads and each FAQ follows the regulation it answers for. A title that is not listed
 * here simply renders as its own row, so a document SBP adds later is never hidden.
 */
interface LawSeries {
  key: string
  label: string
  titles: string[]
}

const SERIES: LawSeries[] = [
  {
    key: 'prudential',
    label: 'Prudential Regulations',
    titles: [
      'Prudential Regulations for Corporate/Commercial Banking',
      'Prudential Regulations for Corporate/Commercial Banking FAQs',
      'Prudential Regulations for Consumer Financing',
      'Prudential Regulations for Microfinance Banks',
      'Prudential Regulations for SME Financing',
      'FAQs - Prudential Regulations for SME Financing',
      'Prudential Regulations for Housing Finance',
      'FAQs-Housing Finance Prudential Regulations',
      'Prudential Regulations for Agriculture Financing',
      'Prudential Regulations for Infrastructure Project Finance (IPF)',
    ],
  },
  {
    key: 'aml',
    label: 'AML / CFT / CPF',
    titles: [
      'Anti-Money Laundering, Combating the Financing of Terrorism & Countering Proliferation Financing (AML/CFT/CPF) Regulations',
      'AML/CFT/CPF Regulations - Guidelines on Targeted Financial Sanctions (TFS) under UNSC Resolutions',
      'AML/CFT/CPF Regulations - Frequently Asked Questions (FAQs) on Targeted Financial Sanctions (TFS) Obligations',
      'Guidelines on Risk based Approach for banks/DFIs/MFBs',
    ],
  },
  {
    key: 'credit-bureaus',
    label: 'Credit bureaus',
    titles: [
      'Credit Bureau Act 2015',
      'Credit Bureaus Amendment Act 2016',
      'Credit Bureau Rules, 2016',
      'Credit Bureau Regulations, 2016',
      'Credit Bureaus Licensing Criteria',
      'Order: Minimum paid up Capital for Credit Bureaus',
    ],
  },
  {
    key: 'sbp',
    label: 'State Bank of Pakistan',
    titles: [
      'State Bank of Pakistan Act, 1956',
      'State Bank of Pakistan (Banking Services Corporation) Ordinance, 2001',
      'Regulations for Lender of Last Resort (LOLR) Facility under Section 17G of the State Bank of Pakistan Act, 1956',
    ],
  },
  {
    key: 'foreign-exchange',
    label: 'Foreign exchange',
    titles: [
      'Foreign Exchange Regulation Act, 1947',
      'Foreign Exchange Manual',
      'Regulatory Framework for Exchange Companies',
    ],
  },
  {
    key: 'coinage',
    label: 'Currency & coinage',
    titles: ['Pakistan Coinage Act, 1906', 'Pakistan Coinage (Amendment) Act, 2013'],
  },
  {
    key: 'microfinance',
    label: 'Microfinance',
    titles: [
      'Microfinance Institutions Ordinance, 2001',
      'Licensing Requirements and Guidelines for Setting Up Microfinance Banks',
      'Guidelines for Commercial Banks to undertake Microfinance Business',
      'Guidelines for Mobile Banking Operations of Microfinance Banks/Institutions',
    ],
  },
  {
    key: 'islamic',
    label: 'Islamic banking',
    titles: [
      'Instructions & Guidelines for Shariah compliance',
      'Guidelines and Criteria for Establishing Islamic Banking Institutions (IBIs) and Commencement of Shariah Compliant Business and Operations by Development Finance Institutions (DFIs)',
      'Guidelines for Conversion of a Conventional Bank into an Islamic Bank',
      'Criteria for Conversion of Conventional Banking Branches Into Islamic Banking Branches',
      'Revised Instructions on Islamic Banking Windows (IBWs) Operations',
      'Risk Management Guidelines for Islamic Banking Institutions',
      'Guidelines for Islamic Microfinance Business',
      'Guidelines for Islamic Microfinance Business by Financial Institutions',
      'Guidelines on Islamic Financing for Agriculture',
    ],
  },
  {
    key: 'payments',
    label: 'Payments, cards & ATMs',
    titles: [
      'Payment Systems and Electronic Fund Transfer Act, 2007',
      'Electronic Transactions Ordinance, 2002',
      'PSD Guidelines for Standardisation of ATM Operations',
      'Draft White Label ATM Guidelines for feedback',
      'PSD Guidelines for Account Holders using Credit/Debit/Smart Cards (URDU)',
      'Frequently Asked Questions (FAQs) on use of Biometric Technology',
      'Digital Financial Services (DFS) - Innovation Challenge Facility',
      'Revised Guidelines- Digital Financial Services (DFS) Innovation Challenge Facility (ICF)',
    ],
  },
  {
    key: 'reporting',
    label: 'Statistical reporting',
    titles: [
      'Reporting Guidelines',
      'Reporting Guides - Monetary and Financial Statistics',
      'Foreign Exchange Returns-Coding system guide',
      'Guidelines for Foreign Investment Survey (FIS)',
      'Guidelines for Coordinated Portfolio Investment Survey (CPIS)',
      'Data Revision Policy',
    ],
  },
  {
    key: 'agriculture',
    label: 'Agriculture financing',
    titles: [
      'Guidelines on Horticulture Financing',
      'Guidelines for Poultry Financing',
      'ACD - Guidelines Fisheries',
    ],
  },
  {
    key: 'investor',
    label: "Investor's guidelines",
    titles: [
      "Investor's Guidelines for Market Treasury Bills",
      "Investor's Guidelines for Pakistan Investment Bonds",
      "Investor's Guidelines for GOP Ijara Sukuk",
    ],
  },
  {
    key: 'licensing',
    label: 'Licensing & establishment',
    titles: [
      'Branch Licensing Policy',
      'Guidelines and Criteria for Setting Up a Commercial Bank',
      'Policy for Opening of Overseas Offices & Establishment of a Subsidiary Banking Company Outside Pakistan',
    ],
  },
]

export const SERIES_BY_TITLE = new Map<string, { series: LawSeries; rank: number }>()
for (const series of SERIES) {
  series.titles.forEach((title, rank) => SERIES_BY_TITLE.set(title, { series, rank }))
}

/** Expansion keys are shared between series and containers; namespace them apart. */
export function seriesKey(key: string): string {
  return `series:${key}`
}

/**
 * A series row and a standalone document row are both "one named thing you can open",
 * so they sort together alphabetically rather than living in separate blocks. That is
 * the same shape containers already had — an expandable row among plain ones.
 */
type TreeEntry =
  | { kind: 'series'; key: string; label: string; items: LawSummary[] }
  | { kind: 'doc'; key: string; label: string; doc: LawSummary }

export function buildLawTree(documents: LawSummary[], typeFilter: string): TreeEntry[] {
  const tops = documents.filter(
    (doc) => !doc.parent_id && (!typeFilter || doc.doc_type === typeFilter),
  )
  const bySeries = new Map<string, LawSummary[]>()
  const entries: TreeEntry[] = []

  for (const doc of tops) {
    const found = SERIES_BY_TITLE.get(doc.display_title)
    if (!found) {
      entries.push({ kind: 'doc', key: doc.id, label: doc.display_title, doc })
      continue
    }
    const bucket = bySeries.get(found.series.key) || []
    bucket.push(doc)
    bySeries.set(found.series.key, bucket)
  }

  for (const series of SERIES) {
    const items = bySeries.get(series.key)
    if (!items?.length) continue
    items.sort(
      (a, b) =>
        (SERIES_BY_TITLE.get(a.display_title)?.rank ?? 0) -
        (SERIES_BY_TITLE.get(b.display_title)?.rank ?? 0),
    )
    // A series of one is not a series — under a type filter most of them shrink to
    // that, and a folder holding a single row is pure friction.
    if (items.length === 1) {
      entries.push({ kind: 'doc', key: items[0].id, label: items[0].display_title, doc: items[0] })
      continue
    }
    entries.push({ kind: 'series', key: series.key, label: series.label, items })
  }

  return entries.sort((a, b) => a.label.localeCompare(b.label))
}
