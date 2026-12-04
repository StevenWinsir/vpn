import { downloadLocation } from '@/lib/server/downloads';
import { missingDownloadResponse, redirectResponse, wantsPage } from '@/lib/download-source';
import { platformOrder, type PlatformId } from '@/lib/downloads';

// /download/get/{platform}/{arch}/{format} (handoff_download.md 6.3, D4, D5): the download
// buttons' only target, and the stable address of the Linux download commands (handoff_linux.md
// 9.4). The backend's redirect is looked up here, its address checked again, and the client sent
// on. A combination that is unknown, withdrawn or unreachable leads a browser back to its card on
// the download page instead of an error; a command-line download (curl, wget: no HTML page wanted)
// gets a 404 instead, so it fails rather than saving the page under the package's name.
export const dynamic = 'force-dynamic';

type Context = { params: Promise<{ platform: string; arch: string; format: string }> };

export async function GET(request: Request, context: Context) {
  const { platform, arch, format } = await context.params;
  const known = platformOrder.includes(platform as PlatformId);
  const location = known ? await downloadLocation(request, { platform, arch, format }) : null;
  if (location) return redirectResponse(location);
  if (!wantsPage(request.headers)) return missingDownloadResponse();
  return redirectResponse(known ? `/download#${platform}` : '/download');
}
