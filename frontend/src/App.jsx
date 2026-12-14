import { memo, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  CheckCircle2,
  Clock,
  Download,
  ExternalLink,
  FolderOpen,
  HardDrive,
  Image,
  Info,
  Layers,
  Link,
  Pause,
  Play,
  PlayCircle,
  RotateCw,
  Search,
  Server,
  Settings,
  Trash2,
  XCircle,
  Zap,
} from 'lucide-react'
import { downloadVersions, mergeDownloads } from './downloadSync.js'
import './index.css'


const API_ROOT = '/api'
const ACTIVE_STATUSES = new Set(['pending', 'extracting', 'downloading', 'paused'])
const FINISHED_STATUSES = new Set(['completed', 'completed_with_errors', 'error', 'failed'])
const DOWNLOAD_DIRECTORIES = [
  ['image_download_dir', 'Image download directory'],
  ['video_download_dir', 'Video download directory'],
]
const CONCURRENCY_PRESETS = [
  {
    id: 'modest',
    label: 'Modest',
    risk: 'Safe',
    description: 'Sensitive sites',
    values: {
      max_concurrent_tasks: 1,
      max_concurrent_items: 2,
      max_global_items: 2,
      max_concurrent_per_host: 1,
      max_extract_concurrency: 1,
      request_timeout_seconds: 45,
    },
  },
  {
    id: 'balanced',
    label: 'Balanced',
    risk: 'Normal',
    description: 'Everyday use',
    values: {
      max_concurrent_tasks: 2,
      max_concurrent_items: 3,
      max_global_items: 6,
      max_concurrent_per_host: 3,
      max_extract_concurrency: 4,
      request_timeout_seconds: 30,
    },
  },
  {
    id: 'aggressive',
    label: 'Aggressive',
    risk: 'Risky',
    description: 'Fast CDNs only',
    values: {
      max_concurrent_tasks: 4,
      max_concurrent_items: 8,
      max_global_items: 24,
      max_concurrent_per_host: 8,
      max_extract_concurrency: 12,
      request_timeout_seconds: 30,
    },
  },
]

const formatBytes = (bytes) => {
  if (!bytes) return '0 B'
  const sizes = ['B', 'KB', 'MB', 'GB', 'TB']
  const index = Math.min(Math.floor(Math.log(bytes) / Math.log(1024)), sizes.length - 1)
  return `${parseFloat((bytes / Math.pow(1024, index)).toFixed(2))} ${sizes[index]}`
}

const formatTime = (seconds) => {
  if (!Number.isFinite(seconds)) return '0s'
  if (seconds < 60) return `${Math.floor(seconds)}s`
  const minutes = Math.floor(seconds / 60)
  const remainder = Math.floor(seconds % 60)
  if (minutes < 60) return `${minutes}m ${remainder}s`
  return `${Math.floor(minutes / 60)}h ${minutes % 60}m`
}

const taskDetails = (value) => {
  if (!value) return {}
  if (typeof value === 'object') return value
  try {
    const parsed = JSON.parse(value)
    return parsed && typeof parsed === 'object' ? parsed : {}
  } catch {
    return {}
  }
}

const apiFetch = async (path, options) => {
  const response = await fetch(`${API_ROOT}${path}`, options)
  if (!response.ok) {
    let message = `Request failed with HTTP ${response.status}`
    try {
      const payload = await response.json()
      message = payload.detail || message
    } catch {
      // The status text above is enough when the server did not return JSON.
    }
    throw new Error(message)
  }
  return response
}

const TaskCard = memo(function TaskCard({
  task,
  number,
  onPause,
  onResume,
  onPrioritize,
  onRestart,
  onDelete,
  onOpen,
  onLogs,
  onDeleteChapter,
}) {
  const details = useMemo(() => taskDetails(task.details), [task.details])
  const chapters = useMemo(
    () => Object.entries(details).filter(([name]) => !name.startsWith('_')),
    [details],
  )
  const meta = details._meta || {}
  const totals = useMemo(
    () => chapters.reduce(
      (result, [, stats]) => ({
        total: result.total + (stats.total || 0),
        done: result.done + (stats.done || 0),
        failed: result.failed + (stats.failed || 0),
        size: result.size + (stats.size_bytes || 0),
      }),
      { total: 0, done: 0, failed: 0, size: 0 },
    ),
    [chapters],
  )
  const visibleChapters = chapters.slice(0, 60)
  const singleMedia = chapters.length === 1 && chapters[0][0] === 'Media' && totals.total === 1
  const unavailable = task.status === 'failed' && meta.phase === 'unavailable'

  let borderColor = 'rgba(255,255,255,0.05)'
  if (task.status === 'completed') borderColor = 'rgba(16,185,129,0.6)'
  if (task.status === 'completed_with_errors') borderColor = 'rgba(234,179,8,0.7)'
  if (task.status === 'extracting') borderColor = 'rgba(59,130,246,0.6)'
  if (['error', 'failed'].includes(task.status)) borderColor = 'rgba(239,68,68,0.6)'

  return (
    <article className="glass-panel" style={{ padding: '1.5rem', border: `3px solid ${borderColor}` }}>
      <div style={{ display: 'flex', gap: '16px', alignItems: 'center' }}>
        {task.thumbnail && (
          <img
            loading="lazy"
            src={`${API_ROOT}/proxy?url=${encodeURIComponent(task.thumbnail)}&referer=${encodeURIComponent(task.url)}`}
            alt="Thumbnail"
            style={{ flexShrink: 0, width: '96px', height: '128px', borderRadius: '8px', objectFit: 'cover' }}
          />
        )}
        <div style={{ flex: 1, minWidth: 0 }}>
          <h3 style={{ display: 'flex', gap: '8px', alignItems: 'center', marginBottom: '4px' }}>
            <span style={{ color: 'var(--text-muted)', fontSize: '0.85rem' }}>#{number}</span>
            <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{task.title}</span>
          </h3>
          <a href={task.url} target="_blank" rel="noreferrer" style={{ display: 'block', maxWidth: '100%', color: 'var(--text-muted)', fontSize: '0.8rem' }}>
            {task.url}
          </a>

          {task.status === 'extracting' && meta.total > 0 && (
            <p style={{ color: '#60a5fa', marginTop: '8px', fontSize: '0.85rem' }}>
              Extracting gallery {meta.completed || 0} / {meta.total}
              {meta.errors ? ` • ${meta.errors} failed` : ''}
            </p>
          )}

          {unavailable ? (
            <p style={{ color: '#fca5a5', marginTop: '8px', fontSize: '0.85rem' }}>{meta.message}</p>
          ) : (
            <div style={{ height: '6px', marginTop: '12px', background: 'rgba(255,255,255,0.1)', borderRadius: '99px', overflow: 'hidden' }}>
              <div style={{ width: `${task.progress}%`, height: '100%', background: 'var(--accent-primary)', transition: 'width .25s ease' }} />
            </div>
          )}

          {visibleChapters.length > 0 && (
            <div style={{ marginTop: '14px', maxHeight: '150px', overflowY: 'auto', display: 'grid', gap: '9px' }}>
              {visibleChapters.map(([chapter, stats], index) => (
                <div key={chapter} style={{ fontSize: '0.78rem' }}>
                  <div style={{ display: 'flex', justifyContent: 'space-between', gap: '12px' }}>
                    <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                      <span style={{ opacity: 0.5, marginRight: '5px' }}>#{index + 1}</span>{chapter}
                    </span>
                    <span style={{ flexShrink: 0 }}>
                      {stats.done || 0} / {stats.total || 0}
                      {stats.failed ? ` (${stats.failed} failed)` : ''}
                      <button
                        className="icon-button danger"
                        onClick={() => singleMedia ? onDelete(task.id) : onDeleteChapter(task.id, chapter)}
                        title={singleMedia ? 'Remove task' : 'Cancel and delete subtask'}
                      >
                        <XCircle size={14} />
                      </button>
                    </span>
                  </div>
                  <div style={{ height: '4px', background: 'rgba(255,255,255,0.1)', borderRadius: '99px', overflow: 'hidden' }}>
                    <div style={{ width: `${stats.total ? ((stats.done || 0) / stats.total) * 100 : 0}%`, height: '100%', background: '#60a5fa' }} />
                  </div>
                </div>
              ))}
              {chapters.length > visibleChapters.length && (
                <small style={{ color: 'var(--text-muted)' }}>{chapters.length - visibleChapters.length} more subtasks hidden for rendering performance.</small>
              )}
            </div>
          )}
        </div>

        <aside style={{ flexShrink: 0, textAlign: 'right' }}>
          {!unavailable && <strong>{task.progress}%</strong>}
          <p style={{ fontSize: '0.82rem', color: 'var(--text-muted)' }}>
            {unavailable ? 'Source unavailable' : task.status}
            {task.priority && <span style={{ color: '#f59e0b', marginLeft: '6px' }}><Zap size={12} /> priority</span>}
          </p>
          {totals.total > 0 && <p><Image size={13} /> {totals.done} / {totals.total}</p>}
          {totals.failed > 0 && <p style={{ color: '#f87171' }}>{totals.failed} failed</p>}
          {totals.size > 0 && <p><HardDrive size={13} /> {formatBytes(totals.size)}</p>}
          {task.status === 'downloading' && meta.downloaded_bytes > 0 && (
            <p><Download size={13} /> {formatBytes(meta.downloaded_bytes)}{meta.speed_bps > 0 ? ` • ${formatBytes(meta.speed_bps)}/s` : ''}</p>
          )}
          {task.status === 'downloading' && meta.eta_seconds !== undefined && <p style={{ color: '#10b981' }}><Clock size={13} /> {formatTime(meta.eta_seconds)}</p>}
          {FINISHED_STATUSES.has(task.status) && meta.total_time_seconds !== undefined && <p><Clock size={13} /> {formatTime(meta.total_time_seconds)}</p>}
          <div style={{ display: 'flex', justifyContent: 'flex-end', gap: '7px', marginTop: '10px' }}>
            <button className="icon-button" onClick={() => onLogs(task.id, task.title)} title="Logs"><Info size={16} /></button>
            <button className="icon-button" onClick={() => onOpen(task.id)} title="Open folder"><FolderOpen size={16} /></button>
            {ACTIVE_STATUSES.has(task.status) && (
              <button
                className="icon-button"
                onClick={() => onPrioritize(task.id)}
                disabled={task.priority}
                title={task.priority ? 'Prioritized: other tasks wait for this one' : 'Prioritize: pause other tasks and download this first'}
                style={task.priority ? { color: '#f59e0b' } : undefined}
              >
                <Zap size={16} />
              </button>
            )}
            {task.status === 'downloading' && <button className="icon-button" onClick={() => onPause(task.id)} title="Pause"><Pause size={16} /></button>}
            {task.status === 'paused' && <button className="icon-button" onClick={() => onResume(task.id)} title="Resume"><Play size={16} /></button>}
            {FINISHED_STATUSES.has(task.status) && <button className="icon-button" onClick={() => onRestart(task.id)} title="Restart"><RotateCw size={16} /></button>}
            <button className="icon-button danger" onClick={() => onDelete(task.id)} title="Delete"><Trash2 size={16} /></button>
          </div>
        </aside>
      </div>
    </article>
  )
})


function Modal({ children, onClose, width = '500px' }) {
  return (
    <div className="modal-backdrop" onMouseDown={(event) => event.target === event.currentTarget && onClose()}>
      <div className="glass-panel" style={{ width, maxWidth: '92vw', maxHeight: '88vh', overflow: 'auto', padding: '2rem', background: '#0f172a' }}>
        {children}
      </div>
    </div>
  )
}


function App() {
  const [url, setUrl] = useState('')
  const [downloads, setDownloads] = useState([])
  const [visibleCount, setVisibleCount] = useState(50)
  const [searchText, setSearchText] = useState('')
  const [connection, setConnection] = useState('Connecting')
  const [plugins, setPlugins] = useState([])
  const [showPlugins, setShowPlugins] = useState(false)
  const [deleteTaskId, setDeleteTaskId] = useState(null)
  const [deleting, setDeleting] = useState(false)
  const [deleteError, setDeleteError] = useState('')
  const [logsModal, setLogsModal] = useState(null)
  const [settings, setSettings] = useState({ ui_scale: 1 })
  const [draftSettings, setDraftSettings] = useState(null)
  const [toast, setToast] = useState(null)
  const downloadsRef = useRef(downloads)
  const scaleSaveTimer = useRef(null)
  const toastTimer = useRef(null)
  const toastSequence = useRef(0)

  const loadSettings = useCallback(async () => {
    const response = await apiFetch('/settings')
    const data = await response.json()
    setSettings(data)
    return data
  }, [])

  const openSettings = async () => {
    try {
      setDraftSettings(await loadSettings())
    } catch (error) {
      window.alert(error.message)
    }
  }

  const openDirectory = async (key) => {
    const directory = draftSettings[key].trim()
    try {
      const response = await apiFetch('/settings/open-download-directory', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ directory }),
      })
      const data = await response.json()
      setDraftSettings((current) => current?.[key]?.trim() === directory
        ? { ...current, [key]: data.directory }
        : current)
    } catch (error) {
      window.alert(error.message)
    }
  }

  const saveSettings = async () => {
    window.clearTimeout(scaleSaveTimer.current)
    try {
      const response = await apiFetch('/settings', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(draftSettings),
      })
      const data = await response.json()
      setSettings(data.settings)
      setDraftSettings(null)
    } catch (error) {
      window.alert(error.message)
    }
  }

  useEffect(() => {
    const timer = window.setTimeout(() => loadSettings().catch(console.error), 0)
    return () => window.clearTimeout(timer)
  }, [loadSettings])

  useEffect(() => {
    let stopped = false
    let timer
    let controller
    const poll = async () => {
      controller = new AbortController()
      let delay = 3000
      try {
        const previous = downloadsRef.current
        const response = await apiFetch('/downloads/sync', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(downloadVersions(previous)),
          signal: controller.signal,
        })
        const data = mergeDownloads(previous, await response.json())
        if (stopped || previous !== downloadsRef.current) return
        if (data !== previous) {
          downloadsRef.current = data
          setDownloads(data)
        }
        if (data.some((task) => ACTIVE_STATUSES.has(task.status))) delay = 750
        setConnection('Connected')
      } catch (error) {
        if (!stopped && error.name !== 'AbortError') setConnection('Disconnected')
      } finally {
        controller = null
        if (!stopped) timer = window.setTimeout(poll, document.hidden ? 5000 : delay)
      }
    }
    const onVisibilityChange = () => {
      if (!document.hidden && !controller) {
        window.clearTimeout(timer)
        poll()
      }
    }
    document.addEventListener('visibilitychange', onVisibilityChange)
    poll()
    return () => {
      stopped = true
      document.removeEventListener('visibilitychange', onVisibilityChange)
      window.clearTimeout(timer)
      controller?.abort()
    }
  }, [])

  const submitDownload = useCallback(async (targetUrl) => {
    if (!targetUrl) return false
    const duplicate = downloadsRef.current.some((task) => task.url === targetUrl)
    if (duplicate && !window.confirm('This URL is already in your tasks. Download it again?')) return false
    await apiFetch('/downloads', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ url: targetUrl }),
    })
    setUrl('')
    return true
  }, [])

  const showToast = useCallback((message) => {
    window.clearTimeout(toastTimer.current)
    toastSequence.current += 1
    setToast({ id: toastSequence.current, message })
    toastTimer.current = window.setTimeout(() => setToast(null), 1500)
  }, [])

  useEffect(() => () => window.clearTimeout(toastTimer.current), [])
  useEffect(() => {
    const paste = (event) => {
      if (['INPUT', 'TEXTAREA'].includes(document.activeElement?.tagName)) return
      const value = event.clipboardData?.getData('Text')?.trim()
      if (value?.startsWith('http://') || value?.startsWith('https://')) {
        event.preventDefault()
        submitDownload(value)
          .then((queued) => queued && showToast('Link added to download queue'))
          .catch((error) => window.alert(error.message))
      }
    }
    window.addEventListener('paste', paste)
    return () => window.removeEventListener('paste', paste)
  }, [showToast, submitDownload])

  useEffect(() => {
    const wheel = (event) => {
      if (!event.ctrlKey) return
      event.preventDefault()
      setSettings((current) => {
        const delta = event.deltaY < 0 ? 0.1 : -0.1
        const next = { ...current, ui_scale: Math.max(0.5, Math.min(1.5, Number(((current.ui_scale || 1) + delta).toFixed(1)))) }
        setDraftSettings((draft) => draft && { ...draft, ui_scale: next.ui_scale })
        window.clearTimeout(scaleSaveTimer.current)
        scaleSaveTimer.current = window.setTimeout(() => {
          apiFetch('/settings', {
            method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(next),
          }).catch(console.error)
        }, 350)
        return next
      })
    }
    window.addEventListener('wheel', wheel, { passive: false })
    return () => {
      window.removeEventListener('wheel', wheel)
      window.clearTimeout(scaleSaveTimer.current)
    }
  }, [])

  const postAction = useCallback((path) => apiFetch(path, { method: 'POST' }).catch((error) => window.alert(error.message)), [])
  const pause = useCallback((id) => postAction(`/downloads/${id}/pause`), [postAction])
  const resume = useCallback((id) => postAction(`/downloads/${id}/resume`), [postAction])
  const prioritize = useCallback((id) => postAction(`/downloads/${id}/prioritize`), [postAction])
  const restart = useCallback((id) => postAction(`/downloads/${id}/restart`), [postAction])
  const openFolder = useCallback((id) => postAction(`/downloads/${id}/open`), [postAction])

  const deleteChapter = useCallback(async (id, chapter) => {
    if (!window.confirm(`Cancel and delete "${chapter}"?`)) return
    await apiFetch(`/downloads/${id}/items/${encodeURIComponent(chapter)}`, { method: 'DELETE' })
  }, [])

  const viewLogs = useCallback(async (id, title) => {
    setLogsModal({ title, logs: 'Loading…' })
    try {
      const response = await apiFetch(`/downloads/${id}/logs`)
      const data = await response.json()
      setLogsModal({ title, logs: data.logs })
    } catch (error) {
      setLogsModal({ title, logs: error.message })
    }
  }, [])

  const deleteTask = useCallback((id) => {
    setDeleteError('')
    setDeleteTaskId(id)
  }, [])

  const confirmDelete = async (deleteFiles) => {
    if (deleting) return
    setDeleting(true)
    setDeleteError('')
    try {
      await apiFetch(`/downloads/${deleteTaskId}?delete_files=${deleteFiles}`, { method: 'DELETE' })
      const remaining = downloadsRef.current.filter((task) => task.id !== deleteTaskId)
      downloadsRef.current = remaining
      setDownloads(remaining)
      setDeleteTaskId(null)
      showToast(deleteFiles ? 'Task and files removed' : 'Task removed. Downloaded files kept.')
    } catch (error) {
      setDeleteError(error.message)
    } finally {
      setDeleting(false)
    }
  }
  const taskNumbers = useMemo(() => new Map(downloads.map((task, index) => [task.id, downloads.length - index])), [downloads])
  const filteredDownloads = useMemo(() => {
    const terms = searchText.toLowerCase().split(/\s+/).filter(Boolean)
    if (terms.length === 0) return downloads
    return downloads.filter((task) => {
      const haystack = [task.title, task.url, task.status, task.id].filter(Boolean).join(' ').toLowerCase()
      return terms.every((term) => haystack.includes(term))
    })
  }, [downloads, searchText])
  const visibleDownloads = filteredDownloads.slice(0, visibleCount)

  return (
    <div className="container" style={{ padding: '0 2rem 2rem', maxWidth: '1200px', margin: '0 auto', zoom: settings.ui_scale || 1 }}>
      <div className="toast-region" aria-live="polite" aria-atomic="true">
        {toast && <div className="quick-toast" key={toast.id} role="status">{toast.message}</div>}
      </div>
      <div className="sticky-header">
        <header className="app-header">
          <div style={{ display: 'flex', alignItems: 'center', gap: '12px' }}>
            <div className="logo"><Download size={24} /></div>
            <div><h1>Ultimate Universal Downloader</h1><p>Bounded concurrent media engine</p></div>
          </div>
          <div style={{ display: 'flex', gap: '10px' }}>
            <button className="btn glass-panel" onClick={() => window.alert(`Backend: ${connection}`)}><Server size={17} /> {connection}</button>
            <button className="btn glass-panel" onClick={async () => { const response = await apiFetch('/plugins'); setPlugins((await response.json()).plugins); setShowPlugins(true) }}><Layers size={17} /> Plugins</button>
            <button className="btn glass-panel" aria-label="Settings" onClick={openSettings}><Settings size={17} /></button>
          </div>
        </header>
        <section className="glass-panel" style={{ padding: '1.5rem' }}>
          <form onSubmit={(event) => { event.preventDefault(); submitDownload(url).catch((error) => window.alert(error.message)) }}>
            <label><Link size={19} /> Paste URL to download</label>
            <div className="input-group">
              <input className="input-field" value={url} onChange={(event) => setUrl(event.target.value)} placeholder="https://example.com/gallery/123" />
              <button className="btn btn-primary" type="submit"><Download size={17} /> Extract</button>
            </div>
          </form>
        </section>
      </div>

      <main>
        <div className="task-heading">
          <h2><PlayCircle size={20} /> Tasks</h2>
          <div style={{ display: 'flex', gap: '8px' }}>
            <button className="btn glass-panel" onClick={() => postAction('/downloads/pause-all')}><Pause size={14} /> Pause all</button>
            <button className="btn glass-panel" onClick={() => postAction('/downloads/resume-all')}><Play size={14} /> Resume all</button>
            <button className="btn glass-panel" onClick={() => postAction('/downloads/retry-failed')} title="Restart every task that finished with errors"><RotateCw size={14} /> Retry failed</button>
            <button className="btn glass-panel" onClick={() => postAction('/downloads/clear-completed')}><CheckCircle2 size={14} /> Clear completed</button>
            <button className="btn glass-panel danger" onClick={async () => { if (window.confirm('Clear task history? Downloaded files are kept.')) await postAction('/downloads/clear-all') }}><Trash2 size={14} /> Clear all</button>
          </div>
        </div>
        <div className="task-search">
          <Search size={16} />
          <input
            className="input-field"
            type="search"
            value={searchText}
            onChange={(event) => { setSearchText(event.target.value); setVisibleCount(50) }}
            placeholder="Search tasks by title, URL or status"
            aria-label="Search tasks"
          />
          {searchText && <small>{filteredDownloads.length} of {downloads.length}</small>}
        </div>
        <div style={{ display: 'grid', gridTemplateColumns: 'minmax(0, 1fr)', gap: '12px' }}>
          {visibleDownloads.length === 0 ? (
            <div className="glass-panel empty-state"><Search size={42} /><p>{searchText ? 'No tasks match your search.' : 'No tasks yet.'}</p></div>
          ) : visibleDownloads.map((task) => (
            <TaskCard
              key={task.id}
              task={task}
              number={taskNumbers.get(task.id)}
              onPause={pause}
              onResume={resume}
              onPrioritize={prioritize}
              onRestart={restart}
              onDelete={deleteTask}
              onOpen={openFolder}
              onLogs={viewLogs}
              onDeleteChapter={deleteChapter}
            />
          ))}
          {visibleCount < filteredDownloads.length && <button className="btn glass-panel" onClick={() => setVisibleCount((count) => count + 50)}>Show 50 more</button>}
        </div>
      </main>

      {showPlugins && (
        <Modal onClose={() => setShowPlugins(false)}>
          <h2>Loaded plugins</h2>
          {plugins.map((plugin) => (
            <div key={plugin.name} className="modal-row">
              {plugin.homepage ? (
                <a
                  className="plugin-link"
                  href={plugin.homepage}
                  target="_blank"
                  rel="noopener noreferrer"
                  title={plugin.homepage}
                >
                  <strong>{plugin.name}</strong>
                  <ExternalLink size={14} aria-hidden="true" />
                </a>
              ) : <strong>{plugin.name}</strong>}
              <small>{plugin.urls.join(', ')}</small>
            </div>
          ))}
        </Modal>
      )}

      {draftSettings && (
        <Modal onClose={() => setDraftSettings(null)} width="520px">
          <h2>Settings</h2>
          {DOWNLOAD_DIRECTORIES.map(([key, label]) => (
            <div key={key} className="directory-setting">
              <label htmlFor={key}>{label}</label>
              <div className="directory-field">
                <input
                  id={key}
                  className="input-field"
                  value={draftSettings[key] || ''}
                  onChange={(event) => setDraftSettings({ ...draftSettings, [key]: event.target.value })}
                />
                <button
                  className="btn directory-open"
                  type="button"
                  title={`Open ${label.toLowerCase()}`}
                  aria-label={`Open ${label.toLowerCase()}`}
                  disabled={!draftSettings[key]?.trim()}
                  onClick={() => openDirectory(key)}
                >
                  <FolderOpen size={16} /><span>Open</span>
                </button>
              </div>
            </div>
          ))}
          <p className="directory-hint">Tasks with both images and videos stay together in the image directory.</p>
          <label className="check"><input type="checkbox" checked={draftSettings.use_playwright ?? true} onChange={(event) => setDraftSettings({ ...draftSettings, use_playwright: event.target.checked })} /> Allow Playwright fallback</label>
          <section className="preset-section" aria-labelledby="performance-preset-title">
            <div className="preset-heading">
              <strong id="performance-preset-title">Performance preset</strong>
              <small>Choose a starting point, review the values, then Save.</small>
            </div>
            <div className="preset-grid">
              {CONCURRENCY_PRESETS.map((preset) => {
                const selected = Object.entries(preset.values).every(([key, value]) => draftSettings[key] === value)
                return (
                  <button
                    className={`preset-card preset-${preset.id}${selected ? ' selected' : ''}`}
                    type="button"
                    key={preset.id}
                    aria-pressed={selected}
                    title={`${preset.label}: ${preset.description}`}
                    onClick={() => setDraftSettings((current) => ({ ...current, ...preset.values }))}
                  >
                    <span><strong>{preset.label}</strong><em>{preset.risk}</em></span>
                    <small>{preset.description}</small>
                  </button>
                )
              })}
            </div>
          </section>
          {[
            ['max_concurrent_tasks', 'Concurrent tasks', 1, 20],
            ['max_concurrent_items', 'Workers per task', 1, 50],
            ['max_global_items', 'Global download limit', 1, 200],
            ['max_concurrent_per_host', 'Per-host download limit', 1, 50],
            ['max_extract_concurrency', 'Extraction concurrency', 1, 50],
            ['request_timeout_seconds', 'Request timeout (seconds)', 5, 300],
          ].map(([key, label, min, max]) => (
            <label key={key}>{label}<input className="input-field compact" type="number" min={min} max={max} value={draftSettings[key]} onChange={(event) => setDraftSettings({ ...draftSettings, [key]: Number(event.target.value) })} /></label>
          ))}
          <label>UI scale: {draftSettings.ui_scale || 1}×<input type="range" min="0.5" max="1.5" step="0.1" value={draftSettings.ui_scale || 1} onChange={(event) => setDraftSettings({ ...draftSettings, ui_scale: Number(event.target.value) })} /></label>
          <small>Concurrency changes apply live. Lower limits let active work finish, then drain to the new limit.</small>
          <div className="modal-actions settings-actions">
            <button className="btn" onClick={() => setDraftSettings(null)}>Cancel</button>
            <button className="btn btn-primary" onClick={saveSettings} disabled={DOWNLOAD_DIRECTORIES.some(([key]) => !draftSettings[key]?.trim())}>Save</button>
          </div>
        </Modal>
      )}

      {deleteTaskId && (
        <Modal onClose={() => !deleting && setDeleteTaskId(null)} width="420px">
          <h2>Delete task</h2>
          <p role="status" style={{ color: 'var(--text-muted)' }}>
            {deleting ? 'Stopping the task and closing files…' : 'Choose whether downloaded files should also be removed.'}
          </p>
          {deleteError && <p role="alert" className="danger">{deleteError}</p>}
          <div className="modal-actions vertical">
            <button className="btn" disabled={deleting} onClick={() => confirmDelete(false)}>Keep downloaded files</button>
            <button className="btn danger" disabled={deleting} onClick={() => confirmDelete(true)}>Delete task and files</button>
          </div>
        </Modal>
      )}

      {logsModal && <Modal onClose={() => setLogsModal(null)} width="800px"><h2>{logsModal.title}</h2><pre className="log-viewer">{logsModal.logs}</pre></Modal>}
    </div>
  )
}

export default App
