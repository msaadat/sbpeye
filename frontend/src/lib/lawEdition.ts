import type { LawDetail, LawSummary, LawVersion } from '@/lib/api'

/**
 * How to label the edition in force, or '' when there is nothing true to say.
 *
 * `version_suffix` is the phrase stripped off SBP's listing title — "(being updated)",
 * "(Updated till July 16, 2026)". It is state rather than name, which is why it renders
 * here instead of in the heading, but it is state *of SBP's copy*: "being updated" is SBP
 * telling visitors their own page is mid-revision.
 *
 * So it can stand in for a missing `version_label` only while SBP's copy is the edition in
 * force. Once an administrator's upload is in force, borrowing the suffix would put SBP's
 * condition on a file SBP has never seen — a consolidated text from pakistancode.gov.pk
 * labelled "Being updated" because of a parenthesis in a title it does not share. An
 * upload with no explicit label has no edition label; the provenance line says where it
 * came from instead.
 */
export function editionLabel(
  doc: LawSummary | LawDetail,
  version?: LawVersion | null,
): string {
  if (version?.version_label) return version.version_label
  if (version && version.source === 'upload') return ''
  return doc.version_suffix || ''
}

export function capitalize(value: string): string {
  return value.charAt(0).toUpperCase() + value.slice(1)
}
