"use client";

import { useSyncExternalStore } from "react";
import { loadLocalVoicebox, subscribeLocalVoicebox } from "./localVoicebox";

const never = () => () => {};

/** The Voicebox address saved in this browser. The server has no localStorage, so it renders null. */
export function useLocalVoicebox(): string | null {
  return useSyncExternalStore(subscribeLocalVoicebox, loadLocalVoicebox, () => null);
}

/** This page's origin. Blank on the server. */
export function useBrowserOrigin(): string {
  return useSyncExternalStore(never, () => window.location.origin, () => "");
}
