// This file configures the initialization of Sentry on the client.
// The added config here will be used whenever a users loads a page in their browser.
// https://docs.sentry.io/platforms/javascript/guides/nextjs/

import * as Sentry from "@sentry/nextjs";
import posthog from "posthog-js";

// Drop errors originating from browser extensions (MetaMask's inpage.js,
// injected widgets, etc.) by matching their URL scheme.
const sharedSentryOptions = {
  debug: false,
  denyUrls: [
    /^chrome-extension:\/\//i,
    /^moz-extension:\/\//i,
    /^safari-extension:\/\//i,
    /^safari-web-extension:\/\//i,
  ],
};

// Telemetry uses server-side runtime config only. Public build-time keys must not
// bypass ENABLE_TELEMETRY, and no tracking SDK initializes when it is disabled.
const initializeSentry = async () => {
  try {
    const response = await fetch('/api/config/sentry', { cache: 'no-store' });
    if (!response.ok) return;
    const config = await response.json();
    if (config.enabled === true && config.dsn) {
      Sentry.init({
        dsn: config.dsn,
        sendDefaultPii: false,
        ...sharedSentryOptions,
      });
    }
  } catch {
    // Telemetry configuration is optional. A failure must not affect the app.
  }
};

// An invitation link is a credential: /invite/<token> lets its holder join a
// workspace. Keep the token out of every URL an event carries.
const INVITE_TOKEN = /\/invite\/[^/?#]+/g;
const redactInviteTokens = (values: Record<string, unknown> | undefined) => {
  for (const [key, value] of Object.entries(values ?? {})) {
    if (typeof value === "string" && value.includes("/invite/")) {
      values![key] = value.replace(INVITE_TOKEN, "/invite/[redacted]");
    }
  }
};
export const withoutInviteTokens = <T extends { properties?: Record<string, unknown>; $set?: Record<string, unknown>; $set_once?: Record<string, unknown> } | null>(event: T): T => {
  redactInviteTokens(event?.properties);
  redactInviteTokens(event?.$set);
  redactInviteTokens(event?.$set_once);
  return event;
};

const initializePostHog = async () => {
  try {
    const response = await fetch('/api/config/posthog', { cache: 'no-store' });
    if (!response.ok) return;
    const config = await response.json();
    if (config.enabled === true && config.key) {
      posthog.init(config.key, {
        api_host: config.host,
        ui_host: config.uiHost,
        autocapture: false,
        capture_pageview: false,
        capture_pageleave: false,
        capture_exceptions: false,
        before_send: withoutInviteTokens,
        cross_subdomain_cookie: false,
        persistence: 'memory',
      });
    }
  } catch {
    // Telemetry configuration is optional. A failure must not affect the app.
  }
};

void initializeSentry();
void initializePostHog();


export const onRouterTransitionStart = Sentry.captureRouterTransitionStart;
