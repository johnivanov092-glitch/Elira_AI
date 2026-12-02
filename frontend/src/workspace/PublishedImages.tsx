import { useState } from "react";
import { DownloadLink } from "../components/DownloadLink";
import { buildApiUrl, type ApiTransport } from "../api/client";
import type { DownloadArtifact } from "./artifacts";

/** Owner 2026-12-02: screenshots Elira gave to the chat showed only as "Скачать" chips;
 *  a published picture is shown in the answer itself, the chip stays for saving it. */
export const IMAGE_NAME_RE = /\.(png|jpe?g|gif|webp|bmp)$/i;

export function PublishedImages({ downloads, apiTransport }: { downloads: DownloadArtifact[]; apiTransport?: ApiTransport }) {
  const [failed, setFailed] = useState<Set<string>>(() => new Set());
  const images = downloads.filter((download) => IMAGE_NAME_RE.test(download.name) && !failed.has(download.key));
  if (!images.length) return null;
  return (
    <div className="my-2 flex flex-wrap gap-2" aria-label="Картинки ответа">
      {images.map((download) => (
        <DownloadLink
          key={download.key}
          data-published-image={download.key}
          url={download.url}
          name={download.name}
          transport={apiTransport}
          title={download.name}
          className="block max-w-[360px] overflow-hidden rounded-xl border border-line bg-surface"
        >
          <img
            src={buildApiUrl(download.url, apiTransport)}
            alt={download.name}
            loading="lazy"
            decoding="async"
            className="block max-h-[280px] w-auto max-w-full object-contain"
            onError={() => setFailed((current) => new Set(current).add(download.key))}
          />
        </DownloadLink>
      ))}
    </div>
  );
}
