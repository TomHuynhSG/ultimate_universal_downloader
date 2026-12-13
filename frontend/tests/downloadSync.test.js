import assert from 'node:assert/strict'
import test from 'node:test'
import { downloadVersions, mergeDownloads } from '../src/downloadSync.js'

test('unchanged polls preserve the task list and send only versions and priority', () => {
  const tasks = [{ id: 'a', updated_at: '2026-01-01T00:00:00', priority: true, details: {} }]
  assert.deepEqual(downloadVersions(tasks), {
    versions: { a: '2026-01-01T00:00:00' },
    priority_id: 'a',
  })
  assert.equal(mergeDownloads(tasks, { ids: ['a'], changed: [] }), tasks)
})

test('polls apply additions, updates, removals and server order while reusing unchanged cards', () => {
  const tasks = [{ id: 'a' }, { id: 'b' }, { id: 'c' }]
  const changed = [{ id: 'a', progress: 100 }, { id: 'd' }]
  const next = mergeDownloads(tasks, { ids: ['d', 'b', 'a'], changed })
  assert.deepEqual(next, [changed[1], tasks[1], changed[0]])
  assert.equal(next[1], tasks[1])
  assert.deepEqual(mergeDownloads(next, { ids: [], changed: [] }), [])
})
