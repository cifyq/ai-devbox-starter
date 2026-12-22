import { ArrowRight, Cable, CircleCheck, FolderGit2, Play, Sparkles, X } from 'lucide-react'
import { Button } from '@/components/ui/button'
import type { AgentProfile } from './api'

export function ProjectSetup({ canCreate, onCreate }: { canCreate: boolean; onCreate: () => void }) {
  return <section className="project-onboarding" aria-labelledby="setup-title">
    <div className="project-onboarding-icon"><FolderGit2 size={28} aria-hidden="true" /></div>
    <div className="setup-intro">
      <h2 id="setup-title">{canCreate ? 'İlk projenizi oluşturun' : 'Projenize erişim bekleniyor'}</h2>
      <p>{canCreate ? 'Boş başlayın, Git deponuzu bağlayın veya Devbox çalışma alanından bir klasör seçin.' : 'Proje sahibi hesabınıza erişim verdiğinde proje burada görünür.'}</p>
      {canCreate && <Button type="button" onClick={onCreate}>Proje oluştur <ArrowRight aria-hidden="true" /></Button>}
    </div>
    {canCreate && <ol className="onboarding-steps">
      <li aria-current="step"><FolderGit2 aria-hidden="true" /><span>Proje oluştur</span></li>
      <li><Cable aria-hidden="true" /><span>Ajanı bağla ve test et</span></li>
      <li><Play aria-hidden="true" /><span>İlk görevi ver</span></li>
    </ol>}
  </section>
}

export function FirstRunSetup({ hasProfiles, profile, tested, canConfigure, onAgents, onGitHub, onDismiss }: {
  hasProfiles: boolean
  profile?: AgentProfile
  tested: boolean
  canConfigure: boolean
  onAgents: () => void
  onGitHub: () => void
  onDismiss: () => void
}) {
  return <section className="project-onboarding run-onboarding" aria-labelledby="setup-title">
    <div className="project-onboarding-icon"><Sparkles size={21} aria-hidden="true" /></div>
    <div className="setup-intro">
      <h2 id="setup-title">İlk kullanım rehberi</h2>
      <p>{profile ? <>{tested ? <><strong>{profile.name}</strong> bağlantı testinden geçti.</>
        : <><strong>{profile.name}</strong> projenizle paylaşılıyor.</>}</>
        : 'Göreviniz için bir ajan profili hazırlayabilir veya GitHub Issue ile otomatik başlatmayı kurabilirsiniz.'}</p>
    </div>
    <div className="onboarding-actions">
      {(!canConfigure && profile) || tested ? <CircleCheck className="onboarding-ready" size={18} aria-label={tested ? 'Bağlantı test edildi' : 'Paylaşılan kodlayıcı hazır'} /> : null}
      <Button variant="ghost" type="button" onClick={onGitHub}>GitHub Issue ile başlat</Button>
      {canConfigure && <Button variant="ghost" type="button" onClick={onAgents}>
        {hasProfiles ? 'Ajanlarıma git' : 'Ajanımı hazırla'}
      </Button>}
      <Button variant="ghost" size="icon" type="button" aria-label="Rehberi gizle" title="Rehberi gizle" onClick={onDismiss}>
        <X aria-hidden="true" />
      </Button>
    </div>
  </section>
}
