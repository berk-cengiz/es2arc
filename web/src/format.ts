import dayjs from "dayjs";
import { getLang, intlLocale, t } from "./i18n";

export const num = (n: number | null | undefined) => (n == null ? "–" : new Intl.NumberFormat(intlLocale()).format(n));

export function bytes(n: number | null | undefined): string {
  if (n == null) return "–";
  const units = ["B", "KB", "MB", "GB", "TB", "PB"];
  let v = n;
  let i = 0;
  while (v >= 1024 && i < units.length - 1) {
    v /= 1024;
    i++;
  }
  return `${v.toLocaleString(intlLocale(), { maximumFractionDigits: v < 10 && i > 0 ? 1 : 0 })} ${units[i]}`;
}

/** Gün biçimi: Türkçe 27.10.2026, İngilizce 2026-10-27. */
export const dayFormat = () => (getLang() === "en" ? "YYYY-MM-DD" : "DD.MM.YYYY");

export const dateTime = (s: string | null | undefined) => (s ? dayjs(s).format(`${dayFormat()} HH:mm:ss`) : "–");
export const dateShort = (s: string | null | undefined) => (s ? dayjs(s).format(dayFormat()) : "–");

/** API'ye giden gün (YYYY-MM-DD). Seçicideki yerel gün olduğu gibi kullanılır. */
export const isoDay = (d: Date) => dayjs(d).format("YYYY-MM-DD");

export const STATUS_COLORS: Record<string, string> = {
  verified: "teal", expired: "gray", ok: "teal", done: "teal", locked: "violet", empty: "gray", skipped: "gray",
  running: "blue", written: "blue", queued: "indigo",
  failed: "red", cancelled: "orange", paused: "yellow", aborted: "orange",
};

const STATUS_LABELS: Record<string, string> = {
  verified: "doğrulandı", expired: "süresi doldu, silindi", ok: "tamam", done: "bitti", locked: "kilitlendi", empty: "boş gün", skipped: "atlandı",
  running: "çalışıyor", written: "yazıldı", queued: "kuyrukta",
  failed: "hatalı", cancelled: "iptal", paused: "duraklatıldı", aborted: "durduruldu",
};

export const statusLabel = (s: string) => (STATUS_LABELS[s] ? t(STATUS_LABELS[s]) : s);

export function duration(seconds: number | null | undefined): string {
  if (seconds == null || !isFinite(seconds)) return "–";
  const s = Math.max(0, Math.round(seconds));
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60);
  if (h) return t("{h} sa {m} dk", { h, m });
  if (m) return t("{m} dk", { m });
  return t("{s} sn", { s });
}

const KIND_LABELS: Record<string, string> = {
  export: "Aktarım (ES → arşiv)", recompact: "Yeniden sıkıştırma", verify: "Doğrulama", lock: "Kilitleme (WORM)", restore: "Geri yazma (arşiv → ES)", index: "Arama indeksi",
};

export const kindLabel = (k: string) => (KIND_LABELS[k] ? t(KIND_LABELS[k]) : k);
