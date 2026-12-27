import { useEffect, useState } from "react";
import { api } from "@/lib/api";
import type { StatusResponse } from "@/lib/api";
import { pollWhileVisible } from "@/lib/visible-poll";

const POLL_MS = 10_000;

export function pollWhileVisible(load: () => void, intervalMs: number) {
  let timer: number | undefined;
  const syncVisibility = () => {
    window.clearInterval(timer);
    if (document.hidden) return;
    load();
    timer = window.setInterval(load, intervalMs);
  };
  syncVisibility();
  document.addEventListener("visibilitychange", syncVisibility);
  return () => {
    document.removeEventListener("visibilitychange", syncVisibility);
    window.clearInterval(timer);
  };
}

/**
 * Light-weight status poll for the app shell (sidebar). The Status page uses
 * its own faster interval; we keep this slower to avoid duplicate load.
 */
export function useSidebarStatus() {
  const [status, setStatus] = useState<StatusResponse | null>(null);

  useEffect(
    () =>
      pollWhileVisible(POLL_MS, [
        (signal) =>
          api
            .getStatus()
            .then((next) => {
              if (!signal.aborted) setStatus(next);
            })
            .catch(() => {}),
      ]),
    [],
  );

  return status;
}
