// Dil desteği (Türkçe / İngilizce). Anahtar Türkçe kaynak metnin kendisidir; İngilizce sözlükte
// karşılığı yoksa Türkçe gösterilir. Parametreler {ad} yer tutucularıyla: t("{n} kayıt", { n: 5 }).
// Dil değişince uygulama ağacı yeniden kurulur (key), böylece modül düzeyindeki t() çağrıları da
// yeni dille çalışır. Sunucudan gelen hata / günlük metinleri çevrilmez.

import { createContext, Fragment, useContext, useEffect, useState, type ReactNode } from "react";
import { DatesProvider } from "@mantine/dates";
import dayjs from "dayjs";
import "dayjs/locale/tr";
import { EN } from "./i18n.en";

export type Lang = "tr" | "en";
const STORAGE_KEY = "es2arc-lang";

function initialLang(): Lang {
  try {
    const saved = localStorage.getItem(STORAGE_KEY);
    if (saved === "tr" || saved === "en") return saved;
  } catch {
    /* depolama kapalı olabilir */
  }
  return (navigator.language || "tr").toLowerCase().startsWith("tr") ? "tr" : "en";
}

let current: Lang = initialLang();

export const getLang = () => current;
/** Intl biçimleri için yerel ayar. */
export const intlLocale = () => (current === "en" ? "en-US" : "tr-TR");

export function t(text: string, params?: Record<string, string | number | null | undefined>): string {
  let s = current === "en" ? (EN[text] ?? text) : text;
  if (params) {
    for (const [k, v] of Object.entries(params)) s = s.split(`{${k}}`).join(String(v ?? ""));
  }
  return s;
}

function apply(lang: Lang) {
  current = lang;
  dayjs.locale(lang);
  document.documentElement.lang = lang;
  document.title = lang === "en" ? "es2arc · Log Archive" : "es2arc · Log Arşivi";
}
apply(current);

interface I18n {
  lang: Lang;
  setLang: (l: Lang) => void;
  t: typeof t;
}

const Ctx = createContext<I18n>({ lang: current, setLang: () => undefined, t });

export function LanguageProvider({ children }: { children: ReactNode }) {
  const [lang, setLangState] = useState<Lang>(current);
  useEffect(() => apply(lang), [lang]);
  const setLang = (l: Lang) => {
    try {
      localStorage.setItem(STORAGE_KEY, l);
    } catch {
      /* yok say */
    }
    apply(l);
    setLangState(l);
  };
  return (
    <Ctx.Provider value={{ lang, setLang, t }}>
      <DatesProvider settings={{ locale: lang, firstDayOfWeek: 1 }}>
        <Fragment key={lang}>{children}</Fragment>
      </DatesProvider>
    </Ctx.Provider>
  );
}

export const useI18n = () => useContext(Ctx);
