/** Preserve only the bounded base64url form issued by the folder API on a login return.
 * The API verifies the signature, workspace and folder after sign-in. */
export function projectFolderCursor(input: string | string[] | null | undefined): string | null {
  const value = Array.isArray(input) ? (input.length === 1 ? input[0] : null) : input;
  if (!value || value.length < 44 || value.length > 2048 || value.length % 4 !== 0) return null;
  return /^[A-Za-z0-9_-]+={0,2}$/.test(value) ? value : null;
}
