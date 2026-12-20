const UUID = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;
const SHORT_COMPOSITION = /^[0-9a-f]{5}$/i;

export function projectLoginReturn(project: string | null, query: URLSearchParams): URLSearchParams | null {
  if (!project || !UUID.test(project)) return null;
  const params = new URLSearchParams({ project });
  for (const name of ["asset", "composition"] as const) {
    const [first, ...duplicates] = query.getAll(name);
    if (first === undefined) continue;
    if (duplicates.length || (!UUID.test(first) && (name !== "composition" || !SHORT_COMPOSITION.test(first)))) {
      return null;
    }
    params.set(name, first);
  }
  return params;
}

export function projectAfterLogin(query: URLSearchParams): string | null {
  if (query.getAll("project").length !== 1) return null;
  const params = projectLoginReturn(query.get("project"), query);
  if (!params) return null;
  const project = params.get("project");
  params.delete("project");
  const search = params.toString();
  return `/projects/${project}${search ? `?${search}` : ""}`;
}
