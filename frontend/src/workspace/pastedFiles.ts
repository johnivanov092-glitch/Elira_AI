/** Files a Ctrl+V should attach: a screenshot or copied files, never an ordinary text paste.
 *  When the clipboard also carries text (a table cell, a web snippet), the text wins and nothing
 *  is attached. A nameless clipboard image ("image.png") gets a readable timestamped name. */
export function pastedFiles(data: DataTransfer | null, now: Date = new Date()): File[] {
  if (!data) return [];
  const files = Array.from(data.items ?? []).filter((item) => item.kind === "file")
    .map((item) => item.getAsFile()).filter((file): file is File => Boolean(file));
  if (!files.length || data.getData("text/plain").trim()) return [];
  const stamp = now.toLocaleTimeString("ru-RU").replace(/:/g, "-");
  return files.map((file, index) => {
    if (!file.type.startsWith("image/") || !/^image\.\w+$/i.test(file.name)) return file;
    const extension = file.type.split("/")[1] || "png";
    const suffix = files.length > 1 ? `-${index + 1}` : "";
    return new File([file], `Скриншот ${stamp}${suffix}.${extension}`, { type: file.type });
  });
}
