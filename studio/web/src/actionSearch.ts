import type { LifecycleAction } from './LifecycleActions'
import { providerNames } from './catalog'

const providersByKind: Record<string, string[]> = {
  task: ['github', 'jira', 'azure-devops'],
  pipeline: ['github', 'azure-devops'],
  deployment: ['github', 'azure-devops'],
  staging: ['http'],
  notification: ['slack', 'teams'],
}

const providerAliases: Record<string, string> = {
  github: 'github', jira: 'jira', 'azure-devops': 'azure azdo devops',
  slack: 'slack', teams: 'teams microsoft ms',
}

const intent: Record<string, string> = {
  'task.update': 'iş takip durum değiştir issue work item ticket boards update status',
  'task.comment': 'yorum yaz ekle sonuç bildir iş takip issue work item ticket boards comment post results',
  'pipeline.run': 'ci cd build github actions workflow iş akışı işlem hattı çalıştır başlat run trigger dağıt deploy',
  'pipeline.propose': 'deploy deployment dağıtım yapılandırması öner taslak pr pull request çekme isteği',
  'staging.verify': 'staging stage preprod test ortamı canlı sağlık doğrula kontrol verify health check smoke',
  'notification.send': 'bildirim bildirimi mesaj mesajı gönder uyarı duyuru yaz kanal notification notify alert message send post channel',
}

export function actionProviders(action: LifecycleAction) {
  return [...new Set(action.resourceKinds.flatMap(kind => providersByKind[kind] ?? []))]
}

const searchWords = (value: string) => value.toLocaleLowerCase('tr-TR').normalize('NFD').replace(/\p{Diacritic}/gu, '')
  .replaceAll('ı', 'i').split(/[^a-z0-9]+/).filter(Boolean)

export function searchTerms(query: string) {
  return searchWords(query).filter(word => !['a', 'e', 'i', 'da', 'de', 'te', 'ta', 'bir', 'ile', 'icin', 've', 'to', 'the', 'via', 'in', 'on', 'with', 'for', 'and'].includes(word))
}

export function matchesSearch(terms: string[], value: string) {
  const words = searchWords(value)
  return terms.every(term => words.some(word => term.length < 3 ? word === term : word.includes(term)))
}

export function isPullRequestSearch(terms: string[]) {
  const repositoryProviders = searchWords(`${providerAliases.github} ${providerAliases['azure-devops']}`)
  const phrase = terms.filter(term => !repositoryProviders.includes(term)).join(' ')
  return ['pr', 'pull request', 'cekme istegi'].includes(phrase)
}

export function serviceActionMatches(actions: LifecycleAction[], terms: string[]): { action: LifecycleAction; provider?: string }[] {
  const providerWords = searchWords(Object.values(providerAliases).join(' '))
  const requested = terms.filter(term => providerWords.includes(term))
  const intentTerms = terms.filter(term => !requested.includes(term))
  return actions.flatMap(action => {
    const detail = `${action.label} ${action.description} ${action.id} ${intent[action.id] ?? ''}`
    if (!matchesSearch(intentTerms, detail)) return []
    if (!requested.length) return [{ action }]
    return actionProviders(action).filter(provider => matchesSearch(requested, `${providerNames[provider] ?? provider} ${providerAliases[provider] ?? ''}`))
      .map(provider => ({ action, provider }))
  })
}
