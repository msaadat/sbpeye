import { displayTitle } from '@/lib/displayTitle'

interface NamedLaw {
  part_label?: string | null
  display_title: string
}

/** Some parts are titled with their own label ("NBFCs"); repeating it reads as a stutter. */
export function lawPartLabel(law: NamedLaw): string {
  const label = law.part_label
  return !label || label === law.display_title ? '' : label
}

/** A law on one line: "Chapter 12: Exports". */
export function lawName(law: NamedLaw): string {
  const part = lawPartLabel(law)
  return `${part ? `${part}: ` : ''}${displayTitle(law.display_title)}`
}

export function lawTypeLabel(value?: string | null): string {
  return value ? value.charAt(0).toUpperCase() + value.slice(1) : 'Document'
}
