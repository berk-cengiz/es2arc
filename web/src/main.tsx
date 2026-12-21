import React from "react";
import ReactDOM from "react-dom/client";
import { BrowserRouter } from "react-router-dom";
import { MantineProvider, createTheme, type CSSVariablesResolver } from "@mantine/core";
import { Notifications } from "@mantine/notifications";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import "@fontsource-variable/inter";
import "@fontsource-variable/jetbrains-mono";
import "@mantine/core/styles.css";
import "@mantine/dates/styles.css";
import "@mantine/charts/styles.css";
import "@mantine/notifications/styles.css";
import "./styles.css";

import { App } from "./App";
import { AuthGate } from "./auth";
import { ApiError } from "./api";
import { LanguageProvider } from "./i18n";

// "Koyu operasyon" teması: koyu lacivert-gri yüzeyler, tek vurgu rengi (signal mavisi), sayılar mono.
const theme = createTheme({
  primaryColor: "signal",
  primaryShade: { light: 6, dark: 5 },
  colors: {
    signal: ["#cde2fb", "#b7d3f6", "#9ec5f4", "#86b6ef", "#6da7ec", "#3987e5", "#2a78d6", "#256abf", "#1c5cab", "#184f95"],
    dark: ["#e6eaf0", "#c3cbd6", "#aab4c2", "#6f7b8d", "#2f3a4a", "#222b38", "#161c26", "#10151d", "#0d1219", "#0b0f15"],
  },
  fontFamily: "Inter Variable, Inter, system-ui, -apple-system, Segoe UI, Roboto, sans-serif",
  fontFamilyMonospace: "JetBrains Mono Variable, JetBrains Mono, ui-monospace, SFMono-Regular, Consolas, monospace",
  headings: { fontWeight: "650" },
  defaultRadius: "md",
  components: {
    Paper: { defaultProps: { radius: "md" } },
    Badge: { defaultProps: { radius: "sm" }, styles: { root: { textTransform: "none", fontWeight: 550, flexShrink: 0, overflow: "visible" }, label: { overflow: "visible" } } },
  },
});

const cssResolver: CSSVariablesResolver = () => ({
  variables: {},
  light: { "--es-surface": "#ffffff", "--es-surface-2": "#f1f3f6", "--mantine-color-body": "#f6f7f9" },
  dark: {
    "--es-surface": "#10151d", "--es-surface-2": "#161c26",
    "--mantine-color-body": "#0b0f15", "--mantine-color-default-border": "#222b38",
    "--mantine-color-dimmed": "#8591a3",
  },
});

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      refetchOnWindowFocus: false,
      retry: (count, err) => !(err instanceof ApiError && err.status < 500) && count < 2,
    },
  },
});

ReactDOM.createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <MantineProvider theme={theme} cssVariablesResolver={cssResolver} defaultColorScheme="dark">
      <LanguageProvider>
        <Notifications position="top-right" />
        <QueryClientProvider client={queryClient}>
          <BrowserRouter>
            <AuthGate>
              <App />
            </AuthGate>
          </BrowserRouter>
        </QueryClientProvider>
      </LanguageProvider>
    </MantineProvider>
  </React.StrictMode>,
);
