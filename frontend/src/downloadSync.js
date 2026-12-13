export function downloadVersions(tasks) {
  return {
    versions: Object.fromEntries(tasks.map((task) => [task.id, task.updated_at])),
    priority_id: tasks.find((task) => task.priority)?.id ?? null,
  }
}

export function mergeDownloads(tasks, { ids, changed }) {
  if (!changed.length && ids.length === tasks.length && ids.every((id, i) => tasks[i].id === id)) {
    return tasks
  }
  // Keep unchanged objects stable so memoized task cards can skip rendering.
  const byId = new Map(tasks.map((task) => [task.id, task]))
  for (const task of changed) byId.set(task.id, task)
  return ids.map((id) => byId.get(id))
}
