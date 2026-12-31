import { Cable, CodeXml, GitBranch, GitPullRequest, Globe, KeyRound, MessageSquare, SquareKanban, Sparkles } from 'lucide-react'
import type { LucideIcon } from 'lucide-react'
import './provider-icon.css'

const icons: Record<string, LucideIcon> = {
  codex: CodeXml, openai: KeyRound, claude: Sparkles, anthropic: KeyRound, copilot: GitPullRequest,
  github: GitBranch, azure: SquareKanban, 'azure-devops': GitBranch, slack: MessageSquare, teams: MessageSquare, jira: SquareKanban, http: Globe,
}

/** One icon and tint per provider, so the same service looks the same on every screen. */
export function ProviderIcon({ provider, size = 18 }: { provider: string; size?: number }) {
  const Icon = icons[provider] ?? Cable
  return <span className={`provider-icon provider-icon-${provider}`} aria-hidden="true"><Icon size={size} /></span>
}
