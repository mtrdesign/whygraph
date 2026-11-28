import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { InfoIcon } from "lucide-react";
import { portalApi, portalKey } from "../../api";
import { Alert, AlertDescription } from "../ui/alert";
import { Button } from "../ui/button";

// Docker Desktop's gRPC FUSE file sharing makes every file operation a round trip to
// the host; VirtioFS is much faster (plan 65 section 4.6). The portal probes the first
// shared folder once at start-up and the state route reports its filesystem type.

const DISMISS_KEY = "whygraph-file-sharing-dismissed";

/** Whether the notice was dismissed in this browser; unreadable storage reads as not dismissed. */
export function fileSharingDismissed(): boolean {
  try {
    return window.localStorage.getItem(DISMISS_KEY) === "1";
  } catch {
    return false;
  }
}

function dismissFileSharing(): void {
  try {
    window.localStorage.setItem(DISMISS_KEY, "1");
  } catch {
    // Private window / blocked storage: the notice comes back on reload.
  }
}

/** Projects-page notice: shown only while the shared folder is on gRPC FUSE, until dismissed. */
export function FileSharingBanner() {
  const state = useQuery({ queryKey: portalKey("state"), queryFn: portalApi.state });
  const [dismissed, setDismissed] = useState(fileSharingDismissed);
  if (state.data?.file_sharing !== "fuse.grpcfuse" || dismissed) return null;
  return (
    <Alert data-testid="file-sharing-notice">
      <InfoIcon />
      <AlertDescription>
        <p>
          Docker Desktop is sharing files through gRPC FUSE. Scans are faster with VirtioFS (Docker
          Desktop, Settings, General).
        </p>
        <div className="mt-2">
          <Button
            size="sm"
            variant="outline"
            onClick={() => {
              dismissFileSharing();
              setDismissed(true);
            }}
          >
            Dismiss
          </Button>
        </div>
      </AlertDescription>
    </Alert>
  );
}
