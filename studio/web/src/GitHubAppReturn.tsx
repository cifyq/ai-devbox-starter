import { useEffect, useRef, useState } from 'react'
import { Button } from '@/components/ui/button'
import { captureGitHubAppReturn, githubAppInstallUrl, sameSource, takeGitHubAppInstallation } from '@/lib/github-source'
import type { GitHubAppCompletion } from '@/lib/github-source'
import { message, projectPath, request } from './api'
import type { Project } from './api'
import { Brand, Feedback } from './ui'

export type GitHubReturn = NonNullable<ReturnType<typeof captureGitHubAppReturn>>

export function GitHubAppReturn({ callback, userId }: { callback: GitHubReturn; userId: string }) {
  const started = useRef(false)
  const [error, setError] = useState<string>()
  const settings = `/?${new URLSearchParams({ project: callback.projectId, view: 'settings', settings: 'github' })}#github-source-heading`

  useEffect(() => {
    if (started.current) return
    started.current = true

    async function resume() {
      const project = projectPath(callback.projectId)
      const app = `${project}/github-source/app`
      if (callback.kind === 'registration') {
        if (!callback.code || !callback.state) {
          throw new Error('GitHub kayıt bilgisi bulunamadı. Proje ayarlarından kurulumu sürdürebilir veya yeniden başlatabilirsiniz.')
        }
        const result = await request<{ installUrl: string }>(`${app}/convert`, 'POST', { code: callback.code, state: callback.state })
        githubAppInstallUrl(result.installUrl)
      } else {
        const source = takeGitHubAppInstallation(callback.projectId, userId, callback.state)
        if (source) {
          const current = await request<Project>(project)
          if (!sameSource(current.source, source)) {
            throw new Error('Kurulum sırasında proje kaynağı değişti. Proje ayarlarında güncel deponun erişimini doğrulayın.')
          }
          await request<GitHubAppCompletion>(`${app}/finish`, 'POST', { source })
        }
      }
      window.location.replace(settings)
    }

    void resume().catch(error => setError(message(error)))
  }, [callback, settings, userId])

  return <main className="launch p-4">
    <section className="panel stack-compact max-w-xl" aria-labelledby="github-return-heading">
      <Brand />
      <h1 id="github-return-heading" className="text-lg font-semibold">GitHub depo erişimi</h1>
      {error ? <>
        <Feedback error={error} />
        <Button asChild className="justify-self-start"><a href={settings}>Proje ayarlarına dön</a></Button>
      </> : <p className="muted" role="status">GitHub bağlantısı kontrol ediliyor…</p>}
    </section>
  </main>
}
