/** Hand a Blob to the browser as a file download via a transient object URL. */
export function saveBlob(blob: Blob, filename: string): void {
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  // Revoke later: Safari and some Firefox versions abort the download if the URL dies at once.
  window.setTimeout(() => URL.revokeObjectURL(url), 30_000);
}

/** `autoapply-export-YYYY-MM-DD.zip` for the given date (UTC, so it matches the server clock). */
export function exportFilename(date: Date = new Date()): string {
  return `autoapply-export-${date.toISOString().slice(0, 10)}.zip`;
}

/** Copy text to the clipboard; resolves false when the browser refuses (insecure context, no permission). */
export async function copyText(text: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    return false;
  }
}
