import { useRef, useState } from 'react'
import { UserPlus } from 'lucide-react'
import { Button } from '@/components/ui/button'
import type { Member, Project, User } from './api'
import { ApiError, projectPath, request } from './api'
import { Feedback, Loading, Modal, useAction, useResource } from './ui'

export function ProjectMembers({ project, user }: { project: Project; user: User }) {
  const [visited, setVisited] = useState(false)
  return <details className="panel project-settings-members" onToggle={event => {
    if (event.currentTarget.open) setVisited(true)
  }}>
    <summary>Proje üyeleri</summary>
    {visited && <MemberList project={project} user={user} />}
  </details>
}

function MemberList({ project, user }: { project: Project; user: User }) {
  const owner = project.role === 'owner'
  const path = projectPath(project.id, '/members')
  const members = useResource<Member[]>(path)
  const [editing, setEditing] = useState<{ member?: Member }>()
  const [removing, setRemoving] = useState<Member & { id: string }>()
  const [success, setSuccess] = useState<string>()
  const addButton = useRef<HTMLButtonElement>(null)

  function saved(member: Member) {
    const list = members.value ?? []
    const updated = list.some(item => item.username === member.username)
    members.replace(updated ? list.map(item => item.username === member.username ? member : item) : [...list, member])
    members.reload()
    setSuccess(`${member.username} için proje erişimi güncellendi.`)
    setEditing(undefined)
  }

  function removed(member: Member) {
    members.replace((members.value ?? []).filter(item => item.id !== member.id))
    members.reload()
    setSuccess(`${member.username} için proje erişimi kaldırıldı.`)
    setRemoving(undefined)
    requestAnimationFrame(() => addButton.current?.focus())
  }

  return <div className="stack-compact">
    <div className="project-settings-members-header">
      <p className="muted">{owner ? 'Üye ekleyin, rol değiştirin veya proje erişimini kaldırın.' : 'Üyeleri ve proje rollerini görüntüleyin.'}</p>
      {owner && <Button ref={addButton} type="button" variant="outline" onClick={() => {
        setSuccess(undefined)
        setEditing({})
      }}><UserPlus aria-hidden="true" /> Üye ekle</Button>}
    </div>
    <Feedback error={members.error} />
    {members.error && <Button type="button" variant="outline" className="justify-self-start" onClick={members.reload}>Üyeleri yeniden yükle</Button>}
    <Feedback success={success} />
    {!members.value && members.pending && <Loading />}
    {members.value && (members.value.length > 0 ? <ul className="project-settings-member-list">
      {members.value.map(item => <li key={item.id ?? item.username}>
        <div className="project-settings-member-identity">
          <strong>{item.username}</strong><span className="subtle-badge">{item.role === 'owner' ? 'Sahip' : 'Üye'}</span>
        </div>
        {owner && item.id && item.id !== user.id && <div className="project-settings-member-actions">
          <Button type="button" variant="ghost" aria-label={`${item.username} rolünü değiştir`} onClick={() => {
            setSuccess(undefined)
            setEditing({ member: item })
          }}>Rolü değiştir</Button>
          <Button type="button" variant="ghost" className="project-settings-remove" aria-label={`${item.username} erişimini kaldır`}
            onClick={() => { if (item.id) { setSuccess(undefined); setRemoving({ ...item, id: item.id }) } }}>Erişimi kaldır</Button>
        </div>}
      </li>)}
    </ul> : <p className="muted">Bu projede üye bulunamadı.</p>)}
    {editing && <MemberAccessDialog path={path} member={editing.member} onClose={() => setEditing(undefined)} onSaved={saved} onConflict={members.reload} />}
    {removing && <RemoveMemberDialog path={path} member={removing} onClose={() => setRemoving(undefined)} onRemoved={() => removed(removing)} />}
  </div>
}

function MemberAccessDialog({ path, member, onClose, onSaved, onConflict }: {
  path: string; member?: Member; onClose: () => void; onSaved: (member: Member) => void; onConflict: () => void
}) {
  const [username, setUsername] = useState(member?.username ?? '')
  const [role, setRole] = useState<Member['role']>(member?.role ?? 'member')
  const action = useAction()
  return <Modal title={member ? `${member.username} rolünü değiştir` : 'Projeye üye ekle'} onClose={onClose} canClose={!action.busy}>
    {!member && <p className="muted">Proje erişimi vermek için üyenin önce Studio hesabını oluşturması gerekir.</p>}
    <form onSubmit={event => {
      event.preventDefault()
      if (!action.busy) void action.act(async () => {
        try {
          onSaved(await request<Member>(path, 'POST', { username, role, createOnly: member ? undefined : true }))
        } catch (error) {
          if (member || !(error instanceof ApiError) || error.status !== 409) throw error
          onConflict()
          throw new Error('Bu kullanıcının proje erişimi zaten var. Diğer üyelerin rollerini üye listesinden değiştirebilirsiniz.')
        }
      })
    }}>
      <label>Kullanıcı adı<input required value={username} readOnly={Boolean(member)} onChange={event => setUsername(event.target.value)} /></label>
      <label>Proje rolü<select value={role} onChange={event => setRole(event.target.value === 'owner' ? 'owner' : 'member')}>
        <option value="member">Üye</option><option value="owner">Sahip</option>
      </select></label>
      <Feedback error={action.error} />
      <Button type="submit" className="justify-self-start" disabled={action.busy}>{member ? 'Rolü kaydet' : 'Proje erişimi ver'}</Button>
    </form>
  </Modal>
}

function RemoveMemberDialog({ path, member, onClose, onRemoved }: {
  path: string; member: Member & { id: string }; onClose: () => void; onRemoved: () => void
}) {
  const action = useAction()
  return <Modal title={`${member.username} erişimini kaldır`} onClose={onClose} canClose={!action.busy}>
    <p><strong>{member.username}</strong> bu projeye erişemeyecek. Studio’da bu üyeye ait tarayıcı ve GitHub uygulaması bağlantıları bu projeden kaldırılacak.</p>
    <Feedback error={action.error} />
    <div className="button-row">
      <Button type="button" variant="outline" disabled={action.busy} onClick={onClose}>Vazgeç</Button>
      <Button type="button" className="button danger" disabled={action.busy} onClick={() => void action.act(async () => {
        await request(`${path}/${encodeURIComponent(member.id)}`, 'DELETE')
        onRemoved()
      })}>Erişimi kaldır</Button>
    </div>
  </Modal>
}
