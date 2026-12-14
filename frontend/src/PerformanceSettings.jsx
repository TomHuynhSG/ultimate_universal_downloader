import { Image, Video } from 'lucide-react'

const IMAGE_FIELDS = [
  ['max_concurrent_items', 'Images per task', 1, 50],
  ['max_concurrent_per_host', 'Images per host', 1, 50],
  ['max_extract_concurrency', 'Parallel page lookups', 1, 50],
]
const VIDEO_FIELDS = [
  ['video_max_concurrent_items', 'Connections per task', 1, 50],
  ['video_max_concurrent_per_host', 'Connections per host', 1, 50],
  ['video_range_connections', 'Ranges per direct video', 1, 8],
  ['video_hls_fragments', 'HLS fragments per video', 1, 16],
]
const SHARED_FIELDS = [
  ['max_concurrent_tasks', 'Active tasks', 1, 20],
  ['max_global_items', 'Total download slots', 1, 200],
  ['request_timeout_seconds', 'Request timeout (s)', 5, 300],
]

function Limits({ fields, draft, update }) {
  return fields.map(([key, label, min, max]) => (
    <label key={key} className="limit-field">
      {label}
      <input
        className="input-field"
        type="number"
        min={min}
        max={max}
        required
        value={draft[key]}
        onChange={({ target }) => update({ [key]: target.value === '' ? '' : Number(target.value) })}
      />
    </label>
  ))
}

function Profile({ title, icon, presets, fields, draft, update, children }) {
  const choices = Object.entries(presets)
  const selected = choices.find(([, values]) =>
    Object.entries(values).every(([key, value]) => draft[key] === value)
  )?.[0]
  return (
    <section className="profile" aria-label={title}>
      <h3>{icon}{title}{!selected && <small>Custom</small>}</h3>
      <div className="profile-options" role="group" aria-label={title + ' preset'}>
        {choices.map(([name, values]) => (
          <button
            key={name}
            type="button"
            aria-pressed={selected === name}
            onClick={() => update(values)}
          >
            {name}
          </button>
        ))}
      </div>
      <Limits fields={fields} draft={draft} update={update} />
      <p>{children}</p>
    </section>
  )
}

export default function PerformanceSettings({ draft, presets, setDraft }) {
  const update = (values) => setDraft((current) => ({ ...current, ...values }))
  const videoCap = Math.min(draft.video_max_concurrent_items, draft.video_max_concurrent_per_host)
  const imageCap = Math.min(draft.max_concurrent_items, draft.max_concurrent_per_host)
  const available = draft.max_global_items
  const images = Math.min(available, imageCap)
  const direct = Math.min(available, videoCap, draft.video_range_connections)
  const hls = Math.min(available, videoCap, draft.video_hls_fragments)
  const slotsNeeded = Math.max(imageCap, Math.min(videoCap, Math.max(draft.video_range_connections, draft.video_hls_fragments)))
  return (
    <div className="performance">
      <h3>Performance presets</h3>
      <p>Choose each profile independently. Use Gentle for restrictive sites and Fast for high-capacity servers.</p>
      <div className="profiles">
        <Profile title="Images" icon={<Image size={18} />} presets={presets.images} fields={IMAGE_FIELDS} draft={draft} update={update}>
          {images > 0 && `One gallery can download up to ${images} ${images === 1 ? 'image' : 'images'} at once from one host.`}
        </Profile>
        <Profile title="Videos" icon={<Video size={19} />} presets={presets.videos} fields={VIDEO_FIELDS} draft={draft} update={update}>
          {direct > 0 && hls > 0 && `One video can use up to ${direct} direct ${direct === 1 ? 'range' : 'ranges'} or ${hls} HLS ${hls === 1 ? 'fragment' : 'fragments'} at once.`}
        </Profile>
      </div>
      <h3>Shared limits</h3>
      <div className="shared-limits">
        <Limits fields={SHARED_FIELDS} draft={draft} update={update} />
      </div>
      {available > 0 && available < slotsNeeded && (
        <p className="slot-hint">
          The shared limit caps both profiles at {available} {available === 1 ? 'slot' : 'slots'}.
          <button type="button" onClick={() => update({ max_global_items: slotsNeeded })}>Use {slotsNeeded} slots</button>
        </p>
      )}
    </div>
  )
}
