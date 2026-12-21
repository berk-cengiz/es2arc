import { useEffect, useMemo, useRef, useState } from "react";
import {
  Alert, Anchor, Autocomplete, Badge, Button, Checkbox, Collapse, Drawer, Group, Menu, NumberInput, Paper, Progress, ScrollArea,
  SegmentedControl, SimpleGrid, Stack, Table, Text, TextInput, Title, UnstyledButton,
} from "@mantine/core";
import { useLocalStorage } from "@mantine/hooks";
import { DatePickerInput } from "@mantine/dates";
import { notifications } from "@mantine/notifications";
import { useMutation, useQuery } from "@tanstack/react-query";
import {
  IconAdjustments, IconArrowDown, IconArrowUp, IconArrowsSort, IconColumns3, IconDownload, IconExternalLink, IconLink,
  IconPlayerStop, IconSearch,
} from "@tabler/icons-react";
import { useSearchParams } from "react-router-dom";
import dayjs from "dayjs";
import { api, download, qs, type ArchiveRange, type SearchProgress, type SearchResult } from "../api";
import { ErrorAlert, JsonView, KeyValue, TenantSourcePicker, WithBlobNotes } from "../components";
import { dateTime, dayFormat, isoDay, num } from "../format";
import { intlLocale, t } from "../i18n";

interface Filters {
  ip: string; ip_prefix: string; user: string; trace_id: string; url_prefix: string;
  level: string | null; app: string; action: string; text: string;
  status_min: number | ""; status_max: number | "";
}

const EMPTY: Filters = {
  ip: "", ip_prefix: "", user: "", trace_id: "", url_prefix: "", level: null, app: "", action: "",
  text: "", status_min: "", status_max: "",
};

// Sabit tablo düzeni: sütunlar sayfaya sığar (yatay kaydırma yok), taşan metin "…" ile kesilir.
// width verilmeyen sütun (mesaj) kalan alanı alır.
// Sonuçlarda tamamen boş gelen sütunlar (ör. kullanıcı alanı olmayan loglar) otomatik gizlenir.
const COLUMNS: { key: string; label: string; mono?: boolean; width?: number | string; numeric?: boolean; always?: boolean }[] = [
  { key: "ts", label: "Zaman", width: 182, mono: true, always: true },
  { key: "source", label: "Kaynak", width: 130 },
  { key: "level", label: "Seviye", width: 108 },
  { key: "src_ip", label: "IP", mono: true, width: 118 },
  { key: "user", label: "Kullanıcı", width: 120 },
  { key: "url", label: "URL", mono: true, width: "24%" },
  { key: "status", label: "Durum", width: 72, numeric: true },
  { key: "message", label: "Mesaj", always: true },
];

type Sort = { key: string; dir: "asc" | "desc" } | null;

const LEVEL_COLORS: Record<string, string> = {
  error: "red", fatal: "red", critical: "red", warning: "yellow", warn: "yellow",
  information: "blue", info: "blue", debug: "gray", verbose: "gray", trace: "gray",
};

type Row = Record<string, string | number | null>;

/** Arama adres çubuğunda tutulur: link paylaşılınca karşı taraf aynı aramayı görür. */
function toParams(tenant: string | null, source: string | null, range: [Date | null, Date | null] | null,
                  f: Filters, limit: number): URLSearchParams {
  const p = new URLSearchParams();
  if (tenant) p.set("tenant", tenant);
  if (source) p.set("source", source);
  if (range?.[0]) p.set("from", isoDay(range[0]));
  if (range?.[1]) p.set("to", isoDay(range[1]));
  Object.entries(f).forEach(([k, v]) => { if (v !== "" && v !== null) p.set(k, String(v)); });
  if (limit !== 500) p.set("limit", String(limit));
  return p;
}

function fromParams(p: URLSearchParams) {
  const f = { ...EMPTY };
  (Object.keys(EMPTY) as (keyof Filters)[]).forEach((k) => {
    const v = p.get(k);
    if (v === null) return;
    (f as Record<string, unknown>)[k] = k === "status_min" || k === "status_max" ? (Number(v) || "") : v;
  });
  const from = p.get("from"), to = p.get("to");
  return {
    tenant: p.get("tenant"), source: p.get("source") ?? "",
    range: from ? [dayjs(from).toDate(), to ? dayjs(to).toDate() : null] as [Date | null, Date | null] : null,
    f, limit: Number(p.get("limit")) || 500,
  };
}

/** Uygulama içi arama linki (yeni sekmede açmak için). */
function searchUrl(params: Record<string, string | null | undefined>): string {
  const p = new URLSearchParams();
  Object.entries(params).forEach(([k, v]) => { if (v) p.set(k, v); });
  return `/search?${p.toString()}`;
}

export function SearchPage() {
  const [params, setParams] = useSearchParams();
  const initial = useMemo(() => fromParams(params), []);  // eslint-disable-line react-hooks/exhaustive-deps
  const [tenant, setTenant] = useState<string | null>(initial.tenant);
  const [source, setSource] = useState<string | null>(initial.source);
  const yesterday = dayjs().subtract(1, "day").toDate();
  // null = tüm arşiv (arşivdeki ilk-son gün sunucuda belirlenir)
  const [range, setRange] = useState<[Date | null, Date | null] | null>(initial.range);
  const archive = useQuery({
    queryKey: ["archive-range", tenant, source],
    enabled: !!tenant,
    queryFn: () => api.get<ArchiveRange>("/api/archive-range" + qs({ tenant, source })),
  });
  const lastDay = archive.data?.last_day ? dayjs(archive.data.last_day) : null;
  const firstDay = archive.data?.first_day ? dayjs(archive.data.first_day) : null;
  const preset = (days: number) => {
    if (!lastDay || !firstDay) return;
    const start = lastDay.subtract(days - 1, "day");
    setRange([(start.isBefore(firstDay) ? firstDay : start).toDate(), lastDay.toDate()]);
  };
  const [f, setF] = useState<Filters>(initial.f);
  const [limit, setLimit] = useState<number>(initial.limit);
  const [substring, setSubstring] = useState(params.get("substring") === "1");
  const [more, setMore] = useState(
    ["ip_prefix", "level", "app", "action", "status_min", "status_max"].some((k) => initial.f[k as keyof Filters] !== "" && initial.f[k as keyof Filters] !== null),
  );
  const [selected, setSelected] = useState<Row | null>(null);

  const set = <K extends keyof Filters>(k: K) => (v: Filters[K]) => setF((s) => ({ ...s, [k]: v }));
  const text = (k: keyof Filters) => ({
    value: f[k] as string,
    onChange: (e: React.ChangeEvent<HTMLInputElement>) => set(k)(e.currentTarget.value as never),
  });

  const searchId = useRef<string | null>(null);
  function body(id: string | null = null) {
    return {
      tenant, source: source || null, search_id: id,
      date_from: range?.[0] ? isoDay(range[0]) : null,
      date_to: range?.[1] ? isoDay(range[1]) : range?.[0] ? isoDay(range[0]) : null,
      ...Object.fromEntries(Object.entries(f).map(([k, v]) => [k, v === "" ? null : v])),
      substring,
      limit,
    };
  }

  const search = useMutation({
    mutationFn: () => {
      searchId.current = crypto.randomUUID();
      return api.post<SearchResult>("/api/search", body(searchId.current));
    },
    onMutate: () => {
      const p = toParams(tenant, source, range, f, limit);
      if (substring) p.set("substring", "1");
      setParams(p, { replace: true });
    },
  });
  // Uzun aramada ilerleme (taranan gün) ve durdurma
  const prog = useQuery({
    queryKey: ["search-progress", searchId.current], enabled: search.isPending, refetchInterval: 1000,
    queryFn: () => api.get<SearchProgress>("/api/search/progress" + qs({ search_id: searchId.current })),
  });
  const stop = () => searchId.current && api.post("/api/search/cancel", { search_id: searchId.current }).catch(() => undefined);
  async function copyLink() {
    try {
      await navigator.clipboard.writeText(window.location.href);
      notifications.show({ color: "teal", message: t("Arama linki kopyalandı") });
    } catch {
      notifications.show({ color: "red", message: t("Link kopyalanamadı; adres çubuğundan kopyalayın") });
    }
  }
  const exporter = useMutation({
    mutationFn: () => download("/api/search/export", body()),
    onError: (e) => notifications.show({ color: "red", title: t("CSV indirilemedi"), message: (e as Error).message }),
  });

  const ready = !!tenant && (range === null || !!range[0]) && (archive.data?.days ?? 0) > 0;
  // Linkle gelindiyse (adreste proje varsa) arşiv bilgisi yüklenince arama kendiliğinden çalışır
  const autoRan = useRef(false);
  useEffect(() => {
    if (!autoRan.current && initial.tenant && ready) {
      autoRan.current = true;
      search.mutate();
    }
  }, [ready]);  // eslint-disable-line react-hooks/exhaustive-deps
  const noFilter = Object.values(f).every((v) => v === "" || v === null);
  const rows: Row[] = (search.data?.rows ?? []).map((r) =>
    Object.fromEntries(search.data!.columns.map((c, i) => [c, r[i]])),
  );

  return (
    <Stack>
      <Title order={3}>{t("Arama")}</Title>
      <Paper withBorder p="md">
        <form onSubmit={(e) => { e.preventDefault(); if (ready) search.mutate(); }}>
          <Stack gap="sm">
            <SimpleGrid cols={{ base: 1, md: 2 }} style={{ alignItems: "start" }}>
              <TenantSourcePicker tenant={tenant} source={source} allSources required
                onChange={(t, s) => { setTenant(t); setSource(s); }} />
              <Stack gap={4}>
                <DatePickerInput type="range" label={t("Tarih aralığı (UTC gün)")} value={range ?? [null, null]}
                  onChange={(v) => setRange(v[0] || v[1] ? v : null)} placeholder={t("Tüm arşiv")} clearable
                  maxDate={yesterday} valueFormat={dayFormat()} allowSingleDateInRange
                  defaultDate={lastDay?.toDate()} key={archive.data?.last_day ?? "x"} />
                <Group gap={6}>
                  <Button size="compact-xs" variant={range === null ? "filled" : "light"} onClick={() => setRange(null)}>{t("Tüm arşiv")}</Button>
                  <Button size="compact-xs" variant="light" disabled={!lastDay} onClick={() => preset(1)}>{t("Son gün")}</Button>
                  <Button size="compact-xs" variant="light" disabled={!lastDay} onClick={() => preset(7)}>{t("Son 7 gün")}</Button>
                  <Button size="compact-xs" variant="light" disabled={!lastDay} onClick={() => preset(30)}>{t("Son 30 gün")}</Button>
                  <Text size="xs" c="dimmed">
                    {!tenant ? "" : archive.data?.days
                      ? t("Arşiv: {a} – {b} ({n} gün)", { a: firstDay!.format(dayFormat()), b: lastDay!.format(dayFormat()), n: num(archive.data.days) })
                      : archive.isLoading ? "" : t("Bu seçimde arşivlenmiş gün yok")}
                  </Text>
                </Group>
              </Stack>
            </SimpleGrid>
            <SimpleGrid cols={{ base: 1, sm: 2, md: 4 }}>
              <TextInput label={t("IP adresi")} placeholder="192.0.2.10" {...text("ip")} />
              <TextInput label={t("Kullanıcı")} {...text("user")} />
              <TextInput label={t("RequestId / iz no")} {...text("trace_id")} />
              <TextInput label={t("URL başlangıcı")} placeholder="/api/fatura" {...text("url_prefix")} />
            </SimpleGrid>
            <Collapse in={more}>
              <SimpleGrid cols={{ base: 1, sm: 2, md: 4 }}>
                <TextInput label={t("IP öneki")} placeholder="10.20." {...text("ip_prefix")} />
                <Autocomplete label={t("Seviye")} value={f.level ?? ""} onChange={(v) => set("level")(v || null)}
                  data={["Fatal", "Error", "Warning", "Information", "Debug"]} />
                <TextInput label={t("Uygulama")} {...text("app")} />
                <TextInput label={t("İşlem (action)")} {...text("action")} />
                <NumberInput label={t("HTTP durum ≥")} min={100} max={599} value={f.status_min} onChange={(v) => set("status_min")(v === "" ? "" : Number(v))} />
                <NumberInput label={t("HTTP durum ≤")} min={100} max={599} value={f.status_max} onChange={(v) => set("status_max")(v === "" ? "" : Number(v))} />
                <NumberInput label={t("En fazla satır")} min={1} max={5000} value={limit} onChange={(v) => setLimit(Number(v) || 500)} />
              </SimpleGrid>
            </Collapse>
            <TextInput label={t("Serbest metin (mesaj ve tüm alanlarda)")}
              description={substring
                ? t("Kelime içinde de aranır: indeks kullanılmaz, her gün baştan sona okunur (en fazla 31 gün).")
                : t("Kelime olarak aranır (fatura no, GUID, hata kodu...); arama indeksiyle yalnız geçtiği dosyalar okunur. Son kelime önek olabilir.")}
              {...text("text")} />
            <Checkbox size="xs" label={t("Kelime içinde de ara (yavaş)")} checked={substring}
              onChange={(e) => setSubstring(e.currentTarget.checked)} />
            <Group justify="space-between">
              <Button variant="subtle" leftSection={<IconAdjustments size={16} />} onClick={() => setMore((m) => !m)}>
                {more ? t("Daha az filtre") : t("Daha fazla filtre")}
              </Button>
              <Group>
                <Button variant="default" leftSection={<IconDownload size={16} />} disabled={!ready}
                  loading={exporter.isPending} onClick={() => exporter.mutate()}>{t("CSV indir")}</Button>
                <Button type="submit" leftSection={<IconSearch size={16} />} disabled={!ready} loading={search.isPending}>{t("Ara")}</Button>
              </Group>
            </Group>
            {noFilter && ready && (
              <Text size="xs" c="dimmed">
                {range === null ? t("Tüm arşivde (31 günden uzun aralıkta) en az bir filtre gerekir.")
                  : t("Filtre girilmezse aralıktaki ilk {n} kayıt gelir.", { n: num(limit) })}
              </Text>
            )}
          </Stack>
        </form>
      </Paper>

      {search.isPending && (
        <Paper withBorder p="sm">
          <Group justify="space-between" mb={6}>
            <Text size="sm">
              {prog.data?.running && prog.data.days_total
                ? t("{a} / {b} gün tarandı · {n} kayıt bulundu", { a: num(prog.data.days_done ?? 0), b: num(prog.data.days_total), n: num(prog.data.rows ?? 0) })
                  + (prog.data.days_skipped ? ` · ${t("indeksle {n} gün atlandı", { n: num(prog.data.days_skipped) })}` : "")
                : t("Aranıyor…")}
            </Text>
            <Button size="xs" color="red" variant="light" leftSection={<IconPlayerStop size={14} />} onClick={stop}>{t("Durdur")}</Button>
          </Group>
          <Progress value={prog.data?.days_total ? ((prog.data.days_done ?? 0) / prog.data.days_total) * 100 : 0} animated size="sm" />
        </Paper>
      )}
      <ErrorAlert error={search.error} />
      {search.data && (
        <Paper withBorder>
          <Group p="sm" justify="space-between">
            <Text size="sm">
              <b>{num(rows.length)}</b> {t("kayıt")} · {(search.data.elapsed_ms / 1000).toLocaleString(intlLocale())} {t("sn")}
              {" · "}{dayjs(search.data.date_from).format(dayFormat())} – {dayjs(search.data.date_to).format(dayFormat())}
            </Text>
            <Group gap="xs">
              {!!search.data.scan?.days_indexed && (
                <Badge color="teal" variant="light">
                  {t("İndeks: {a}/{b} gün, {s} gün okunmadan atlandı", { a: num(search.data.scan.days_indexed), b: num(search.data.scan.days_done), s: num(search.data.scan.days_skipped) })}
                </Badge>
              )}
              {search.data.cancelled && (
                <Badge color="orange" variant="light">{t("Durduruldu; o ana kadar bulunanlar gösteriliyor")}</Badge>
              )}
              {search.data.truncated && (
                <Badge color="yellow" variant="light">{t("Sınıra ulaşıldı; filtreyi daraltın ya da CSV indirin")}</Badge>
              )}
              <Button size="xs" variant="default" leftSection={<IconLink size={14} />} onClick={copyLink}>{t("Linki kopyala")}</Button>
              <ColumnMenu rows={rows} />
            </Group>
          </Group>
          {rows.length === 0 ? (
            <Alert m="sm" color="gray">{t("Kayıt bulunamadı.")}</Alert>
          ) : (
            <ResultsTable rows={rows} onSelect={setSelected} />
          )}
        </Paper>
      )}

      <RecordDrawer tenant={tenant} row={selected} onSelect={setSelected} onClose={() => setSelected(null)} />
    </Stack>
  );
}

const COLS_KEY = "es2arc-search-columns";

function useHiddenColumns() {
  return useLocalStorage<string[]>({ key: COLS_KEY, defaultValue: [] });
}

/** Sütunları göster/gizle (tercih tarayıcıda saklanır). */
function emptyColumns(rows: Row[]) {
  return new Set(COLUMNS.filter((c) => !c.always && rows.every((r) => r[c.key] == null || r[c.key] === "")).map((c) => c.key));
}

function ColumnMenu({ rows }: { rows: Row[] }) {
  const [hidden, setHidden] = useHiddenColumns();
  const empty = useMemo(() => emptyColumns(rows), [rows]);
  return (
    <Menu position="bottom-end" closeOnItemClick={false} withinPortal>
      <Menu.Target>
        <Button size="xs" variant="default" leftSection={<IconColumns3 size={14} />}>
          {t("Sütunlar")}{hidden.length ? ` (${COLUMNS.length - hidden.length}/${COLUMNS.length})` : ""}
        </Button>
      </Menu.Target>
      <Menu.Dropdown>
        {COLUMNS.map((c) => (
          <Menu.Item key={c.key} disabled={c.always} onClick={() => setHidden((h) => h.includes(c.key) ? h.filter((k) => k !== c.key) : [...h, c.key])}>
            <Checkbox size="xs" label={empty.has(c.key) ? `${t(c.label)} (${t("bu sonuçlarda boş")})` : t(c.label)}
              checked={!hidden.includes(c.key)} disabled={c.always} readOnly styles={{ input: { cursor: "pointer" }, label: { cursor: "pointer" } }} />
          </Menu.Item>
        ))}
        <Menu.Divider />
        <Menu.Item disabled={!hidden.length} onClick={() => setHidden([])}>{t("Tümünü göster")}</Menu.Item>
      </Menu.Dropdown>
    </Menu>
  );
}

function ResultsTable({ rows, onSelect }: { rows: Row[]; onSelect: (r: Row) => void }) {
  const [hidden] = useHiddenColumns();
  const [sort, setSort] = useState<Sort>(null);
  const empty = useMemo(() => emptyColumns(rows), [rows]);
  const cols = COLUMNS.filter((c) => !hidden.includes(c.key) && !empty.has(c.key));
  const sorted = useMemo(() => {
    if (!sort) return rows;
    const col = COLUMNS.find((c) => c.key === sort.key);
    const mul = sort.dir === "asc" ? 1 : -1;
    return [...rows].sort((a, b) => {
      const x = a[sort.key], y = b[sort.key];
      if (x == null || x === "") return 1;   // boşlar her zaman sonda
      if (y == null || y === "") return -1;
      if (col?.numeric) return (Number(x) - Number(y)) * mul;
      return String(x).localeCompare(String(y), intlLocale(), { numeric: true }) * mul;
    });
  }, [rows, sort]);
  // asc → desc → sıralama yok
  const cycle = (key: string) => setSort((s) => !s || s.key !== key ? { key, dir: "asc" } : s.dir === "asc" ? { key, dir: "desc" } : null);

  return (
    <ScrollArea h="calc(100vh - 420px)" mih={300} type="auto" scrollbars="y">
      <Table highlightOnHover stickyHeader verticalSpacing={6} fz="sm" layout="fixed" className="results-table">
        <colgroup>{cols.map((c) => <col key={c.key} style={c.width ? { width: c.width } : undefined} />)}</colgroup>
        <Table.Thead>
          <Table.Tr>
            {cols.map((c) => {
              const active = sort?.key === c.key;
              const Ico = !active ? IconArrowsSort : sort.dir === "asc" ? IconArrowUp : IconArrowDown;
              return (
                <Table.Th key={c.key} ta={c.numeric ? "right" : undefined}>
                  <UnstyledButton className="th-sort" data-active={active || undefined} onClick={() => cycle(c.key)}
                    title={t("Sırala (yalnız yüklenen kayıtlar)")}>
                    <span>{t(c.label)}</span>
                    <Ico size={13} stroke={2} />
                  </UnstyledButton>
                </Table.Th>
              );
            })}
          </Table.Tr>
        </Table.Thead>
        <Table.Tbody>
          {sorted.map((r, i) => (
            <Table.Tr key={i} className="result-row" onClick={() => onSelect(r)}>
              {cols.map((c) => {
                const v = r[c.key];
                const text = c.key === "ts" ? dateTime(v as string) : v == null ? "" : String(v);
                return (
                  <Table.Td key={c.key} title={text} ta={c.numeric ? "right" : undefined}
                    className={c.mono ? "num" : undefined}>
                    {c.key === "level" && v
                      ? <Badge size="sm" variant="light" color={LEVEL_COLORS[String(v).toLowerCase()] ?? "gray"}>{String(v)}</Badge>
                      : text}
                  </Table.Td>
                );
              })}
            </Table.Tr>
          ))}
        </Table.Tbody>
      </Table>
    </ScrollArea>
  );
}

function RecordDrawer({ tenant, row, onSelect, onClose }: {
  tenant: string | null; row: Row | null; onSelect: (r: Row) => void; onClose: () => void;
}) {
  const rec = useQuery({
    queryKey: ["record", tenant, row?.source, row?.date, row?.es_id],
    enabled: !!row && !!tenant,
    queryFn: () => api.get<Record<string, unknown>>("/api/record" + qs({
      tenant, source: row!.source as string, date: row!.date as string,
      es_id: row!.es_id as string, es_index: row!.es_index as string,
    })),
  });
  const r = rec.data;
  return (
    <Drawer opened={!!row} onClose={onClose} position="right" size="xl" title={<Title order={4}>{t("Kayıt ayrıntısı")}</Title>}>
      <ErrorAlert error={rec.error} />
      {rec.isLoading && <Text c="dimmed">{t("Yükleniyor…")}</Text>}
      {r && (
        <Stack>
          <KeyValue rows={[
            [t("Zaman"), dateTime(r.ts as string)],
            [t("Kaynak / gün"), `${row?.source} / ${r.date}`],
            [t("Uygulama"), r.app as string], [t("Sunucu"), r.host as string], [t("Seviye"), r.level as string],
            ["IP", <span className="mono">{r.src_ip as string}</span>],
            [t("Kullanıcı"), r.user as string], [t("İşlem"), r.action as string],
            ["URL", <span className="mono">{r.url as string}</span>], [t("HTTP durum"), r.status as number],
            ["RequestId", <span className="mono">{r.trace_id as string}</span>],
            [t("ES indeks / id"), <span className="mono">{r.es_index as string} / {r.es_id as string}</span>],
          ]} />
          <div>
            <Text fw={600} size="sm" mb={4}>{t("Mesaj")}</Text>
            <Paper withBorder p="xs"><pre className="json-view"><WithBlobNotes text={(r.message as string) ?? ""} /></pre></Paper>
          </div>
          <div>
            <Text fw={600} size="sm" mb={4}>{t("Diğer alanlar (raw)")}</Text>
            <Paper withBorder p="xs"><JsonView value={r.raw} /></Paper>
          </div>
          <Text size="xs" c="dimmed">{t("Sarı işaretli {{blob:…}} notları arşive alınırken çıkarılan gömülü belgelerdir (hash, boyut, tür).")}</Text>
          {row && tenant && <ContextPanel tenant={tenant} row={row} onSelect={onSelect} />}
        </Stack>
      )}
    </Drawer>
  );
}

type ContextMode = "trace" | "ip";

/** Bir kaydın çevresi: aynı RequestId'li kayıtlar ya da aynı IP'nin ±1 dakikası. */
function ContextPanel({ tenant, row, onSelect }: { tenant: string; row: Row; onSelect: (r: Row) => void }) {
  const hasTrace = !!row.trace_id, hasIp = !!row.src_ip;
  const [mode, setMode] = useState<ContextMode>(hasTrace ? "trace" : "ip");
  const ts = dayjs(row.ts as string);
  const day = dayjs(row.date as string);
  const req = mode === "trace"
    ? { trace_id: row.trace_id as string, date_from: day.subtract(1, "day").format("YYYY-MM-DD"), date_to: day.add(1, "day").format("YYYY-MM-DD") }
    : { ip: row.src_ip as string, ts_from: ts.subtract(1, "minute").toISOString(), ts_to: ts.add(1, "minute").toISOString(),
        date_from: ts.subtract(1, "minute").toISOString().slice(0, 10), date_to: ts.add(1, "minute").toISOString().slice(0, 10) };
  const enabled = mode === "trace" ? hasTrace : hasIp;
  const q = useQuery({
    queryKey: ["context", tenant, row.source, row.es_id, mode],
    enabled,
    queryFn: () => api.post<SearchResult>("/api/search", { tenant, source: row.source, ...req, limit: 200 }),
  });
  const rows: Row[] = (q.data?.rows ?? []).map((r) => Object.fromEntries(q.data!.columns.map((c, i) => [c, r[i]])));
  const link = mode === "trace"
    ? searchUrl({ tenant, source: row.source as string, trace_id: row.trace_id as string, from: req.date_from, to: req.date_to })
    : searchUrl({ tenant, source: row.source as string, ip: row.src_ip as string, from: req.date_from, to: req.date_to });

  if (!hasTrace && !hasIp) return null;
  return (
    <div>
      <Group justify="space-between" mb={6}>
        <Text fw={600} size="sm">{t("Bağlam")}</Text>
        <Group gap="xs">
          <SegmentedControl size="xs" value={mode} onChange={(v) => setMode(v as ContextMode)} data={[
            { value: "trace", label: t("Aynı RequestId"), disabled: !hasTrace },
            { value: "ip", label: t("Aynı IP · ±1 dk"), disabled: !hasIp },
          ]} />
          <Anchor size="xs" href={link} target="_blank" title={t("Ana aramada yeni sekmede aç")}>
            <IconExternalLink size={14} style={{ verticalAlign: "middle" }} /> {t("Aramada aç")}
          </Anchor>
        </Group>
      </Group>
      <ErrorAlert error={q.error} />
      {q.isLoading && <Text size="sm" c="dimmed">{t("Yükleniyor…")}</Text>}
      {q.data && (
        <Paper withBorder>
          <Text size="xs" c="dimmed" px="xs" pt={6}>
            {t("{n} kayıt", { n: num(rows.length) })}{q.data.truncated ? ` · ${t("ilk 200 gösteriliyor")}` : ""}
          </Text>
          <ScrollArea.Autosize mah={320} type="auto">
            <Table fz="xs" verticalSpacing={3} highlightOnHover layout="fixed" className="results-table">
              <colgroup><col style={{ width: 172 }} /><col style={{ width: 96 }} /><col /></colgroup>
              <Table.Tbody>
                {rows.map((r, i) => {
                  const current = r.es_id === row.es_id;
                  return (
                    <Table.Tr key={i} className="result-row" onClick={() => !current && onSelect(r)}
                      bg={current ? "var(--mantine-primary-color-light)" : undefined}>
                      <Table.Td className="num">{dateTime(r.ts as string)}</Table.Td>
                      <Table.Td>{r.level ? <Badge size="xs" variant="light" color={LEVEL_COLORS[String(r.level).toLowerCase()] ?? "gray"}>{String(r.level)}</Badge> : ""}</Table.Td>
                      <Table.Td title={String(r.message ?? "")}>{String(r.url ?? "")} {String(r.message ?? "")}</Table.Td>
                    </Table.Tr>
                  );
                })}
              </Table.Tbody>
            </Table>
          </ScrollArea.Autosize>
        </Paper>
      )}
    </div>
  );
}
