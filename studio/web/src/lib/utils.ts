import { clsx, type ClassValue } from 'clsx'
import { twMerge } from 'tailwind-merge'

export function cn(...inputs: ClassValue[]) {
  return twMerge(clsx(inputs))
}

export function isInsideOpenSelect(target: EventTarget | null) {
  return target instanceof Element && CSS.supports('selector(select:open)') && !!target.closest('select:open')
}
