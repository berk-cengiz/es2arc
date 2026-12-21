import { useState } from "react";
import {
  ActionIcon, Alert, Anchor, Badge, Button, Grid, Group, NumberInput, Pagination, Paper, Progress, SegmentedControl, SimpleGrid,
  Stack, Table, Text, TextInput, Title, Tooltip,
} from "@mantine/core";
import { BarChart, LineChart } from "@mantine/charts";
import { notifications } from "@mantine/notifications";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  IconAlertTriangle, IconCalendarClock, IconEye, IconEyeOff, IconGripVertical, IconLayoutGrid, IconPlayerPause,
  IconRestore, IconServerOff, IconTrashX, IconX,
} from "@tabler/icons-react";
import dayjs from "dayjs";
import { useNavigate } from "react-router-dom";
import { api, type EsLoad, type OverviewData, type ResourceSeries } from "../api";
import { useIsAdmin } from "../auth";
import { ErrorAlert, Stat, StatusBadge } from "../components";
import { bytes, dateShort, dateTime, dayFormat, duration, kindLabel, num } from "../format";
import { intlLocale, t } from "../i18n";

const GB = 1024 ** 3;

type WidgetId = "stats" | "attention" | "progress" | "running" | "storage" | "freshness" | "daily" | "ratio" | "projection" | "resources" | "esload";
interface LayoutItem { id: WidgetId; span: 6 | 12; hidden: boolean }

const WIDGETS: { id: WidgetId; title: string; span: 6 | 12 }[] = [
  { id: "stats", title: "Özet", span: 12 },
  { id: "attention", title: "Dikkat gerektirenler", span: 12 },
  { id: "progress", title: "Arşivleme ilerlemesi", span: 12 },
  { id: "running", title: "Çalışan ve bekleyen işler", span: 6 },
  { id: "storage", title: "Depolama", span: 6 },
  { id: "freshness", title: "Proje güncelliği", span: 12 },
  { id: "daily", title: "Son 30 günde arşive eklenen veri", span: 6 },
  { id: "ratio", title: "Sıkıştırma oranı", span: 6 },
  { id: "projection", title: "Saklama süresi sonunda tahmini arşiv boyutu", span: 12 },
  { id: "resources", title: "Kaynak kullanımı", span: 12 },
  { id: "esload", title: "ES yükü", span: 12 },
];
const DEFAULT_LAYOUT: LayoutItem[] = WIDGETS.map((w) => ({ id: w.id, span: w.span, hidden: false }));

/** Kayıtlı düzeni bugünkü kart listesine uydurur: bilinmeyenleri atar, yeni kartları sona ekler. */
function mergeLayout(saved: LayoutItem[] | null | undefined): LayoutItem[] {
  if (!saved?.length) return DEFAULT_LAYOUT;
  const known = new Set(WIDGETS.map((w) => w.id));
  const items = saved.filter((i) => known.has(i.id));
  const have = new Set(items.map((i) => i.id));
  // Yeni kartlar varsayılan sıradaki yerlerine eklenir
  DEFAULT_LAYOUT.forEach((d, idx) => { if (!have.has(d.id)) items.splice(Math.min(idx, items.length), 0, d); });
  return items;
}

export function OverviewPage() {
  const qc = useQueryClient();
  const q = useQuery({ queryKey: ["overview"], queryFn: () => api.get<OverviewData>("/api/overview"), refetchInterval: 30_000 });
  const saved = useQuery({ queryKey: ["layout", "overview"], queryFn: () => api.get<{ items: LayoutItem[] | null }>("/api/me/layout/overview") });
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState<LayoutItem[]>(DEFAULT_LAYOUT);
  const [dragId, setDragId] = useState<WidgetId | null>(null);
  const layout = editing ? draft : mergeLayout(saved.data?.items);

  const save = useMutation({
    mutationFn: (items: LayoutItem[]) => api.put("/api/me/layout/overview", { items }),
    onSuccess: () => { qc.invalidateQueries({ queryKey: ["layout", "overview"] }); setEditing(false); },
    onError: (e) => notifications.show({ color: "red", message: (e as Error).message }),
  });
  const reset = useMutation({
    mutationFn: () => api.del("/api/me/layout/overview"),
    onSuccess: () => { qc.invalidateQueries({ queryKey: ["layout", "overview"] }); setDraft(DEFAULT_LAYOUT); },
  });

  const update = (id: WidgetId, patch: Partial<LayoutItem>) =>
    setDraft((d) => d.map((i) => (i.id === id ? { ...i, ...patch } : i)));
  const moveBefore = (from: WidgetId, to: WidgetId) => setDraft((d) => {
    if (from === to) return d;
    const item = d.find((i) => i.id === from)!;
    const rest = d.filter((i) => i.id !== from);
    const at = rest.findIndex((i) => i.id === to);
    const fromIdx = d.findIndex((i) => i.id === from);
    const toIdx = d.findIndex((i) => i.id === to);
    rest.splice(fromIdx < toIdx ? at + 1 : at, 0, item);
    return rest;
  });

  const o = q.data;
  const render = (id: WidgetId) => {
    if (!o) return null;
    switch (id) {
      case "stats":
        return (
          <SimpleGrid cols={{ base: 2, md: 5 }}>
            <Stat label={t("Arşiv boyutu")} value={bytes(o.totals.bytes)} />
            <Stat label={t("ES'e göre")} value={o.totals.ratio ? o.totals.ratio.toLocaleString(intlLocale(), { maximumFractionDigits: 1 }) : "–"}
              unit={o.totals.ratio ? t("kat küçük") : undefined}
              hint={o.totals.ratio
                ? t("ölçülen günlerde ES {e} → arşiv {a}", { e: bytes(o.totals.es_bytes), a: bytes(o.totals.bytes_with_es) })
                : t("ölçüm yeni aktarımlarla gelir")} />
            <Stat label={t("Kayıt")} value={num(o.totals.rows)} />
            <Stat label={t("Doğrulanmış gün")} value={num(o.totals.days)} />
            <Stat label={t("Kilitli gün (WORM)")} value={num(o.totals.locked_days)} />
          </SimpleGrid>
        );
      case "attention": return <Attention o={o} />;
      case "progress": return <ArchiveProgress o={o} />;
      case "running": return <Running o={o} />;
      case "storage": return <StorageCard o={o} />;
      case "freshness": return <Freshness o={o} />;
      case "daily": return <DailyChart o={o} />;
      case "ratio": return <RatioChart o={o} />;
      case "projection": return <Projection o={o} />;
      case "resources": return <Resources />;
      case "esload": return <EsLoadCard />;
    }
  };

  return (
    <Stack>
      <Group justify="space-between">
        <Group gap="sm">
          <Title order={3}>{t("Genel bakış")}</Title>
          {o && <Text size="xs" c="dimmed">{t("Güncellendi: {at}", { at: dateTime(o.generated_at) })}</Text>}
        </Group>
        {editing ? (
          <Group gap="xs">
            <Button size="xs" variant="subtle" color="gray" leftSection={<IconRestore size={14} />} loading={reset.isPending}
              onClick={() => reset.mutate()}>{t("Varsayılana dön")}</Button>
            <Button size="xs" variant="default" onClick={() => setEditing(false)}>{t("Vazgeç")}</Button>
            <Button size="xs" loading={save.isPending} onClick={() => save.mutate(draft)}>{t("Kaydet")}</Button>
          </Group>
        ) : (
          <Button size="xs" variant="subtle" leftSection={<IconLayoutGrid size={14} />}
            onClick={() => { setDraft(mergeLayout(saved.data?.items)); setEditing(true); }}>{t("Düzeni değiştir")}</Button>
        )}
      </Group>
      {editing && (
        <Alert variant="light" color="indigo">
          {t("Kartları tutamaklarından sürükleyerek sıralayın; genişliği ve görünürlüğü kart başlığından değiştirin. Düzen size özeldir.")}
        </Alert>
      )}
      <ErrorAlert error={q.error} />
      {q.isLoading && <Text c="dimmed">{t("Yükleniyor…")}</Text>}
      {o && (
        <Grid gutter="md" className="overview-grid">
          {layout.filter((i) => editing || !i.hidden).map((item) => {
            const w = WIDGETS.find((x) => x.id === item.id)!;
            const content = render(item.id);
            if (!editing) {
              return content ? <Grid.Col key={item.id} span={{ base: 12, lg: item.span }}>{content}</Grid.Col> : null;
            }
            return (
              <Grid.Col key={item.id} span={{ base: 12, lg: item.span }}>
                <div
                  draggable
                  onDragStart={(e) => { setDragId(item.id); e.dataTransfer.effectAllowed = "move"; }}
                  onDragOver={(e) => { e.preventDefault(); if (dragId && dragId !== item.id) moveBefore(dragId, item.id); }}
                  onDragEnd={() => setDragId(null)}
                  className="layout-card"
                  data-dragging={dragId === item.id || undefined}
                  data-hidden={item.hidden || undefined}
                >
                  <Group justify="space-between" mb="xs" wrap="nowrap">
                    <Group gap={6} wrap="nowrap">
                      <IconGripVertical size={16} style={{ cursor: "grab" }} />
                      <Text size="sm" fw={600}>{t(w.title)}</Text>
                    </Group>
                    <Group gap={6} wrap="nowrap">
                      <SegmentedControl size="xs" value={String(item.span)} onChange={(v) => update(item.id, { span: Number(v) as 6 | 12 })}
                        data={[{ value: "6", label: t("Yarım") }, { value: "12", label: t("Tam") }]} />
                      <Tooltip label={item.hidden ? t("Göster") : t("Gizle")}>
                        <ActionIcon variant="subtle" color="gray" onClick={() => update(item.id, { hidden: !item.hidden })}
                          aria-label={item.hidden ? t("Göster") : t("Gizle")}>
                          {item.hidden ? <IconEyeOff size={16} /> : <IconEye size={16} />}
                        </ActionIcon>
                      </Tooltip>
                    </Group>
                  </Group>
                  <div style={{ pointerEvents: "none" }}>{content ?? <Text size="sm" c="dimmed">{t("Bu kartta şu an gösterilecek veri yok.")}</Text>}</div>
                </div>
              </Grid.Col>
            );
          })}
        </Grid>
      )}
    </Stack>
  );
}

function Attention({ o }: { o: OverviewData }) {
  const navigate = useNavigate();
  if (!o.attention.length) return null;  // sorun yoksa kart hiç görünmez
  return (
    <Alert color="orange" variant="light" title={t("Dikkat gerektirenler")} icon={<IconAlertTriangle size={18} />}>
      <Stack gap={4}>
        {o.attention.map((a, i) => {
          let icon = <IconAlertTriangle size={14} />;
          let text = "";
          let to = "/tasks";
          switch (a.kind) {
            case "global_pause":
              icon = <IconPlayerPause size={14} />;
              text = t("Tüm işler duraklatılmış") + (a.by ? ` (${a.by})` : "");
              break;
            case "at_risk":
              icon = <IconTrashX size={14} />;
              text = a.soonest <= 0
                ? t("{n} gün arşivlenmeden ES'ten silinmek üzere (ilki bugün)", { n: a.days })
                : t("{n} gün arşivlenmeden ES'ten silinmek üzere (ilki {d} gün içinde)", { n: a.days, d: a.soonest });
              to = "/status";
              break;
            case "failed_tasks":
              icon = <IconX size={14} />;
              text = t("{n} iş hatalı ya da hata nedeniyle duraklatılmış (#{ids})", { n: a.count, ids: a.ids.join(", #") });
              break;
            case "failed_days":
              icon = <IconX size={14} />;
              text = t("{n} gün hatalı durumda", { n: a.count });
              to = "/status";
              break;
            case "no_worker":
              icon = <IconServerOff size={14} />;
              text = t("Kuyrukta iş var ama çalıştıracak worker yok: {k}", { k: a.kinds.map(kindLabel).join(", ") });
              break;
            case "worker_down":
              icon = <IconServerOff size={14} />;
              text = t("{n} worker yanıt vermiyor", { n: a.workers.length });
              break;
            case "catalog_backup":
              text = a.error ? t("Katalog yedeği alınamadı: {e}", { e: a.error })
                : a.at ? t("Katalog yedeği eski (son: {d})", { d: dateShort(a.at) })
                : t("Katalog yedeği henüz hiç alınmadı");
              to = "/overview";
              break;
          }
          return (
            <Group key={i} gap={6} wrap="nowrap">
              {icon}
              <Anchor size="sm" onClick={() => navigate(to)}>{text}</Anchor>
            </Group>
          );
        })}
      </Stack>
    </Alert>
  );
}

function Running({ o }: { o: OverviewData }) {
  const navigate = useNavigate();
  return (
    <Paper withBorder p="md">
      <Group justify="space-between" mb="sm">
        <Text fw={600}>{t("Çalışan ve bekleyen işler")}</Text>
        <Anchor size="sm" onClick={() => navigate("/tasks?group=active")}>
          {o.active_counts ? t("Tüm liste ({n})", { n: num(o.active_counts.running + o.active_counts.queued) }) : t("Tümü")} →
        </Anchor>
      </Group>
      {o.active_counts && (
        <Text size="xs" c="dimmed" mt={-6} mb="sm">
          {t("{r} çalışıyor · {q} bekliyor", { r: num(o.active_counts.running), q: num(o.active_counts.queued) })}
        </Text>
      )}
      {o.running.length === 0 && <Text size="sm" c="dimmed">{t("Şu an çalışan iş yok.")}</Text>}
      <Stack gap="sm">
        {o.running.map((j) => {
          const p = j.progress;
          const total = Math.max(1, j.days_total);
          const dayPart = j.status === "running" && p.of ? (p.done ?? 0) / p.of : 0;
          const left = j.days_total - j.days_ok - j.days_failed;
          const eta = j.status === "running" && j.avg_day_seconds && left > 0 ? j.avg_day_seconds * (left - dayPart) : null;
          return (
            <div key={j.id}>
              <Group justify="space-between" gap="xs" wrap="nowrap">
                <Text size="sm" fw={550} truncate>#{j.id} · {kindLabel(j.kind)} · {j.tenant_id}/{j.source_name}</Text>
                <StatusBadge status={j.status} />
              </Group>
              <Progress.Root size={6} mt={8}>
                <Progress.Section value={(j.days_ok / total) * 100} color="teal" />
                <Progress.Section value={(j.days_failed / total) * 100} color="red" />
                {j.status === "running" && <Progress.Section value={Math.max(1.5, 100 / total)} className="prog-current" />}
              </Progress.Root>
              <Group gap="md" mt={6}>
                <Text size="xs" c="dimmed"><span className="num">{num(j.days_ok)} / {num(j.days_total)}</span> {t("gün")}</Text>
                {j.status === "running" && p.day && <Text size="xs" c="dimmed"><span className="num">{dateShort(p.day)}</span>{p.message ? `: ${p.message}` : ""}</Text>}
                {j.status === "running" && p.rate ? <Text size="xs" c="dimmed"><span className="num">{num(Math.round(p.rate))}</span> {t("kayıt/sn")}</Text> : null}
                {eta != null && <Text size="xs" c="dimmed">{t("kalan ~{d}", { d: duration(eta) })}</Text>}
              </Group>
            </div>
          );
        })}
      </Stack>
    </Paper>
  );
}

function StorageCard({ o }: { o: OverviewData }) {
  const isAdmin = useIsAdmin();
  const qc = useQueryClient();
  const [editing, setEditing] = useState(false);
  const [gb, setGb] = useState<number | "">(o.storage.capacity_gb ?? "");
  const save = useMutation({
    mutationFn: () => api.put("/api/settings/storage-capacity", { gb: gb === "" ? null : gb }),
    onSuccess: () => { setEditing(false); qc.invalidateQueries({ queryKey: ["overview"] }); },
    onError: (e) => notifications.show({ color: "red", message: (e as Error).message }),
  });
  const cap = o.storage.capacity_gb ? o.storage.capacity_gb * GB : null;
  const usedPct = cap ? (o.storage.used_bytes / cap) * 100 : null;
  const projPct = cap ? (o.storage.projected_bytes / cap) * 100 : null;
  return (
    <Paper withBorder p="md">
      <Group justify="space-between" mb="sm">
        <Text fw={600}>{t("Depolama")}</Text>
        {isAdmin && !editing && <Anchor size="sm" onClick={() => setEditing(true)}>{t("Kapasiteyi ayarla")}</Anchor>}
      </Group>
      {editing ? (
        <Group align="flex-end">
          <NumberInput label={t("Arşive ayrılan kapasite (GB)")} value={gb} onChange={(v) => setGb(v === "" ? "" : Number(v))} min={0} w={220} />
          <Button size="sm" loading={save.isPending} onClick={() => save.mutate()}>{t("Kaydet")}</Button>
          <Button size="sm" variant="default" onClick={() => setEditing(false)}>{t("Vazgeç")}</Button>
        </Group>
      ) : (
        <Stack gap={6}>
          <Group justify="space-between">
            <Text size="sm">{t("Kullanılan (es2arc)")}</Text>
            <Text size="sm" fw={600} className="num">{bytes(o.storage.used_bytes)}{cap ? ` / ${bytes(cap)}` : ""}</Text>
          </Group>
          {usedPct != null && (
            <Progress.Root size={10}>
              <Progress.Section value={Math.min(100, Math.max(0.4, usedPct))}
                color={usedPct > 85 ? "red" : usedPct > 70 ? "yellow" : "signal"} />
              {projPct != null && projPct > usedPct && (
                <Progress.Section value={Math.min(100, projPct) - Math.min(100, usedPct)} className="hatched" />
              )}
            </Progress.Root>
          )}
          <Group justify="space-between">
            <Text size="sm">{t("Gereken en yüksek alan (tahmini)")}{usedPct != null ? ` (${t("taralı")})` : ""}</Text>
            <Text size="sm" fw={600} className="num" c={projPct && projPct > 100 ? "red" : undefined}>
              {o.storage.projected_bytes ? bytes(o.storage.projected_bytes) : "–"}
              {projPct ? ` (${t("kapasitenin %{p}", { p: Math.round(projPct) })})` : ""}
            </Text>
          </Group>
          {!cap && <Text size="xs" c="dimmed">{t("Kapasite girilirse doluluk ve uyarı gösterilir.")}</Text>}
          <Text size="xs" c="dimmed">{t("Tahmin: kaynak başına ortalama günlük arşiv boyutu × 365 × saklama yılı.")}</Text>
        </Stack>
      )}
    </Paper>
  );
}

/** Tüm arşivin ilerlemesi: ES'te verisi olan günlerden kaçı arşivde, son 7 günün hızına göre tahmini bitiş. */
const PAGE = 10;

/** Kaynak listelerinde ortak: ad süzgeci + 10'arlı sayfalama. */
function usePaged<T extends { source_name: string; tenant_name?: string; tenant_id?: string }>(rows: T[]) {
  const [q, setQ] = useState("");
  const [page, setPage] = useState(1);
  const needle = q.trim().toLocaleLowerCase(intlLocale());
  const filtered = needle
    ? rows.filter((f) => `${f.tenant_name ?? ""} ${f.tenant_id ?? ""} ${f.source_name}`.toLocaleLowerCase(intlLocale()).includes(needle))
    : rows;
  const pages = Math.max(1, Math.ceil(filtered.length / PAGE));
  const cur = Math.min(page, pages);
  const view = filtered.slice((cur - 1) * PAGE, cur * PAGE);
  const search = rows.length > PAGE && (
    <TextInput size="xs" w={200} placeholder={t("Proje / kaynak ara")} value={q}
      onChange={(e) => { setQ(e.currentTarget.value); setPage(1); }} />
  );
  const pager = pages > 1 && (
    <Group justify="space-between" mt="sm">
      <Text size="xs" c="dimmed">{t("{a}–{b} / {n} kaynak", { a: (cur - 1) * PAGE + 1, b: (cur - 1) * PAGE + view.length, n: filtered.length })}</Text>
      <Pagination size="sm" total={pages} value={cur} onChange={setPage} />
    </Group>
  );
  return { view, search, pager, filtered };
}

const compact = (n: number) => new Intl.NumberFormat(intlLocale(), { notation: "compact", maximumFractionDigits: 1 }).format(n);
type PG = OverviewData["progress_groups"][number];
type PJ = OverviewData["projection_groups"][number];
const groupName = (g: { tenant_name: string; server: string | null }) => g.server ? `${g.tenant_name} · ${g.server}` : g.tenant_name;

function useOpen() {
  const [open, setOpen] = useState<Set<string>>(new Set());
  const toggle = (k: string) => setOpen((s) => { const n = new Set(s); if (n.has(k)) n.delete(k); else n.add(k); return n; });
  return { open, toggle };
}

function LoadBadge({ l }: { l: PG["load"] }) {
  if (!l) return null;
  const st = l.block ? { color: "red", label: l.status === "unreachable" ? t("ulaşılamıyor") : t("duraklatıldı") }
    : l.cap === 1 ? { color: "orange", label: t("yoğun") }
    : l.cap ? { color: "yellow", label: t("sakinleşiyor") }
    : { color: "teal", label: t("sakin") };
  const caps = [l.cap, l.peak_cap].filter((c): c is number => !!c);
  return (
    <Tooltip label={l.reason ?? ""} disabled={!l.reason}>
      <Badge variant="light" color={st.color}>
        {st.label}{caps.length ? ` · ${t("en fazla {n} dilim", { n: Math.min(...caps) })}` : ""}{l.peak_cap && (!l.cap || l.peak_cap <= l.cap) ? ` (${t("mesai")})` : ""}
      </Badge>
    </Tooltip>
  );
}

function ArchiveProgress({ o }: { o: OverviewData }) {
  const { open, toggle } = useOpen();
  const rows = [...(o.progress_groups ?? [])].sort((a, b) => (b.eta_days ?? 1e9) - (a.eta_days ?? 1e9) || b.remaining_rows - a.remaining_rows);
  if (!rows.length) return (
    <Paper withBorder p="md">
      <Text fw={600}>{t("Arşivleme ilerlemesi")}</Text>
      <Text size="sm" c="dimmed">{t("ES bakımı önbelleği boş; ES bakımı ekranından yenileyin.")}</Text>
    </Paper>
  );
  return (
    <Paper withBorder p="md">
      <Text fw={600}>{t("Arşivleme ilerlemesi")}</Text>
      <Text size="xs" c="dimmed" mb="sm">{t("ES'teki geçmiş verinin tamamı arşivlenene kadar kalan süre. Bir ES'ten aynı anda tek aktarım çalıştığı için sunucu başına: kalan kayıt ÷ (son 7 günde günlük aktarılan − ES'e günlük gelen yeni kayıt).")}</Text>
      <Stack gap="md">
        {rows.map((g) => {
          const k = `${g.tenant_id}|${g.url}`;
          const done = g.remaining_rows === 0;
          return (
            <Stack key={k} gap={6}>
              <Group justify="space-between" gap="xs" style={{ cursor: "pointer" }} onClick={() => toggle(k)}>
                <Group gap={6}>
                  <Text size="sm" fw={600}>{open.has(k) ? "▾" : "▸"} {groupName(g)}</Text>
                  <LoadBadge l={g.load} />
                </Group>
                {done ? <Badge variant="light" color="teal">{t("Yakalandı")}</Badge>
                  : g.eta_days != null
                    ? <Badge variant="light" color={g.eta_days > 60 ? "orange" : "blue"} size="lg">{t("{n} gün kaldı · {d}", { n: num(g.eta_days), d: dateShort(g.eta!) })}</Badge>
                    : <Badge variant="light" color="gray">{t("Hız yeni veriye yetmiyor; tahmin yok")}</Badge>}
              </Group>
              <Progress value={g.pct * 100} size="lg" color={done ? "teal" : "blue"} />
              <Group gap="lg" style={{ rowGap: 4 }}>
                <Text size="xs" c="dimmed" className="num">{t("Arşivde {a} kayıt · kalan {r} kayıt ({d} gün) · %{p}", { a: compact(g.archived_rows), r: compact(g.remaining_rows), d: num(g.remaining_days), p: (g.pct * 100).toFixed(1) })}</Text>
                <Text size="xs" c="dimmed" className="num">{t("Hız: {r}/gün · yeni gelen: {i}/gün", { r: compact(g.rate_rows), i: compact(g.inflow_rows) })}</Text>
                {g.bottleneck && g.bottleneck.share >= 0.3 && (
                  <Text size="xs" c="orange" className="num">{t("Darboğaz: {s} (kalanın %{p})", { s: g.bottleneck.source_name, p: Math.round(g.bottleneck.share * 100) })}</Text>
                )}
              </Group>
              {open.has(k) && (
                <Table verticalSpacing={4} fz="xs" mt={4}>
                  <Table.Thead>
                    <Table.Tr>
                      <Table.Th>{t("Kaynak")}</Table.Th><Table.Th ta="right">{t("Kalan kayıt")}</Table.Th>
                      <Table.Th ta="right">{t("Kalan gün")}</Table.Th><Table.Th>{t("İlk eksik gün")}</Table.Th>
                      <Table.Th ta="right">{t("Arşivde")}</Table.Th><Table.Th ta="right">{t("Hız (kayıt/gün)")}</Table.Th>
                    </Table.Tr>
                  </Table.Thead>
                  <Table.Tbody>
                    {g.sources.map((s) => (
                      <Table.Tr key={s.source_name}>
                        <Table.Td>{s.source_name}</Table.Td>
                        <Table.Td ta="right" className="num">{s.remaining_rows ? compact(s.remaining_rows) : "–"}</Table.Td>
                        <Table.Td ta="right" className="num">{s.remaining_days ? num(s.remaining_days) : "–"}</Table.Td>
                        <Table.Td>{s.first_missing ? dateShort(s.first_missing) : <Badge size="xs" variant="light" color="teal">{t("Tamamlandı")}</Badge>}</Table.Td>
                        <Table.Td ta="right" className="num">{compact(s.archived_rows)}</Table.Td>
                        <Table.Td ta="right" className="num">{s.rate_rows ? compact(s.rate_rows) : "–"}</Table.Td>
                      </Table.Tr>
                    ))}
                  </Table.Tbody>
                </Table>
              )}
            </Stack>
          );
        })}
      </Stack>
    </Paper>
  );
}

function Freshness({ o }: { o: OverviewData }) {
  const navigate = useNavigate();
  // Önce otomatik arşivlenen ve geride kalanlar
  const rows = [...o.freshness].sort((a, b) => Number(b.scheduled) - Number(a.scheduled)
    || (b.days_behind ?? -1) - (a.days_behind ?? -1)
    || `${a.tenant_name}/${a.source_name}`.localeCompare(`${b.tenant_name}/${b.source_name}`));
  const { view, search, pager } = usePaged(rows);
  return (
    <Paper withBorder p="md">
      <Group justify="space-between" mb="sm">
        <Text fw={600}>{t("Proje güncelliği")}</Text>
        {search}
      </Group>
      <Table verticalSpacing={6} fz="sm">
        <Table.Thead>
          <Table.Tr>
            <Table.Th>{t("Proje / kaynak")}</Table.Th><Table.Th>{t("Arşivdeki son gün")}</Table.Th>
            <Table.Th>{t("ES'teki son kayıt")}</Table.Th><Table.Th>{t("Geride")}</Table.Th>
            <Table.Th>{t("Otomatik arşivleme")}</Table.Th><Table.Th ta="right">{t("Boyut")}</Table.Th>
          </Table.Tr>
        </Table.Thead>
        <Table.Tbody>
          {view.map((f) => (
            <Table.Tr key={`${f.tenant_id}/${f.source_name}`}>
              <Table.Td>{f.tenant_name} / {f.source_name}</Table.Td>
              <Table.Td>{f.last_day ? dateShort(f.last_day) : <Text size="sm" c="dimmed">{t("henüz yok")}</Text>}</Table.Td>
              <Table.Td>
                {f.es_error ? <Tooltip label={f.es_error}><Badge color="gray" variant="light">{t("ulaşılamadı")}</Badge></Tooltip>
                  : f.es_last_day ? dateShort(f.es_last_day) : "–"}
              </Table.Td>
              <Table.Td>
                <Group gap={4}>
                  {f.days_behind == null ? "–" : f.days_behind <= 1
                    ? <Badge color="teal" variant="light">{t("güncel")}</Badge>
                    : <Badge color={f.days_behind > 7 ? "orange" : "yellow"} variant="light">{t("{n} gün", { n: f.days_behind })}</Badge>}
                  {f.missing_days > 0 && (
                    <Tooltip label={t("ES'te verisi olup henüz arşivlenmemiş gün; ilki {d}", { d: f.first_missing ? dateShort(f.first_missing) : "-" })}>
                      <Badge color="orange" variant="light" style={{ cursor: "pointer" }} onClick={() => navigate("/status")}>
                        {t("{n} gün arşivlenmedi", { n: num(f.missing_days) })}
                      </Badge>
                    </Tooltip>
                  )}
                </Group>
              </Table.Td>
              <Table.Td>
                {f.scheduled
                  ? <Group gap={4}><IconCalendarClock size={14} /><Text size="sm">{f.next_window ? dayjs(f.next_window).format(`${dayFormat()} HH:mm`) : "–"}</Text></Group>
                  : <Text size="sm" c="dimmed">{t("kapalı")}</Text>}
              </Table.Td>
              <Table.Td ta="right">{bytes(f.bytes)}</Table.Td>
            </Table.Tr>
          ))}
        </Table.Tbody>
      </Table>
      {pager}
    </Paper>
  );
}

/** Son 30 gün: her gün için 0 dahil tam seri (boş günler grafikte boşluk olarak görünsün). */
function last30(o: OverviewData) {
  const by = new Map(o.daily.map((d) => [d.on_day, d]));
  return Array.from({ length: 30 }, (_, i) => {
    const day = dayjs().subtract(29 - i, "day").format("YYYY-MM-DD");
    const d = by.get(day);
    return {
      day: dayjs(day).format(dayFormat().replace("YYYY", "").replace(/^[-.]|[-.]$/g, "")),
      gb: d ? +(d.bytes / GB).toFixed(2) : 0,
      rows: d?.rows ?? 0,
      days: d?.days ?? 0,
      ratio: d && d.es_bytes ? +(d.es_bytes / d.bytes).toFixed(1) : null,
    };
  });
}

function DailyChart({ o }: { o: OverviewData }) {
  const data = last30(o);
  const any = data.some((d) => d.gb > 0);
  return (
    <Paper withBorder p="md">
      <Text fw={600}>{t("Son 30 günde arşive eklenen veri")}</Text>
      <Text size="xs" c="dimmed" mb="sm">{t("GB, işin bittiği güne göre")}</Text>
      {any ? (
        <BarChart h={220} data={data} dataKey="day" series={[{ name: "gb", label: t("Arşiv (GB)"), color: "signal.5" }]}
          tickLine="none" gridAxis="y" withLegend={false} barProps={{ radius: [4, 4, 0, 0] }} strokeDasharray="3 3"
          xAxisProps={{ tick: { fontFamily: "var(--mantine-font-family-monospace)", fontSize: 11, fill: "currentColor" } }}
          yAxisProps={{ tick: { fontFamily: "var(--mantine-font-family-monospace)", fontSize: 11, fill: "currentColor" } }}
          valueFormatter={(v) => `${v.toLocaleString(intlLocale())} GB`} />
      ) : <Text size="sm" c="dimmed">{t("Son 30 günde arşive eklenen gün yok.")}</Text>}
    </Paper>
  );
}

function RatioChart({ o }: { o: OverviewData }) {
  const data = last30(o).filter((d) => d.ratio != null);
  return (
    <Paper withBorder p="md">
      <Text fw={600}>{t("Sıkıştırma oranı")}</Text>
      <Text size="xs" c="dimmed" mb="sm">{t("ES'teki tahmini boyut ÷ arşiv boyutu (kat)")}</Text>
      {data.length ? (
        <LineChart h={220} data={data} dataKey="day" series={[{ name: "ratio", label: t("Oran (kat)"), color: "signal.5" }]}
          tickLine="none" gridAxis="y" withLegend={false} curveType="monotone" strokeWidth={2} dotProps={{ r: 4 }} strokeDasharray="3 3"
          xAxisProps={{ tick: { fontFamily: "var(--mantine-font-family-monospace)", fontSize: 11, fill: "currentColor" } }}
          yAxisProps={{ tick: { fontFamily: "var(--mantine-font-family-monospace)", fontSize: 11, fill: "currentColor" } }}
          valueFormatter={(v) => `×${v.toLocaleString(intlLocale())}`} />
      ) : <Text size="sm" c="dimmed">{t("Oran, ES boyut tahmini olan yeni aktarımlarla görünür.")}</Text>}
    </Paper>
  );
}

function Projection({ o }: { o: OverviewData }) {
  const { open, toggle } = useOpen();
  const rows: PJ[] = o.projection_groups ?? [];
  if (!rows.length) return null;
  const big = (p: { projected_bytes: number; caught_up_bytes: number }) => Math.max(p.projected_bytes, p.caught_up_bytes);
  const max = Math.max(...rows.map(big));
  const sum = (f: (p: PJ) => number) => rows.reduce((a, p) => a + f(p), 0);
  const daily = sum((p) => p.daily_bytes);
  return (
    <Paper withBorder p="md">
      <Text fw={600}>{t("Saklama süresi sonunda tahmini arşiv boyutu")}</Text>
      <Text size="sm">{t("Bugün {c} · geçmiş bitince {u} · saklama sonunda {p} · büyüme {m}/ay", { c: bytes(sum((p) => p.current_bytes)), u: bytes(sum((p) => p.caught_up_bytes)), p: bytes(sum((p) => p.projected_bytes)), m: bytes(daily * 30) })}</Text>
      <Text size="xs" c="dimmed" mb="sm">{t("Kayıt başına arşiv boyutu × kayıt sayısı. Geçmiş bitince: bugünkü arşiv + ES'te kalan arşivlenmemiş kayıtlar. Saklama sonunda: ES'e son 7 günde günde gelen kayıt × 365 × saklama yılı (süresi dolan eski günler düşmüş olur).")}</Text>
      <Table verticalSpacing={6} fz="sm">
        <Table.Thead>
          <Table.Tr>
            <Table.Th>{t("Proje / sunucu")}</Table.Th><Table.Th ta="right">{t("Bugün")}</Table.Th>
            <Table.Th ta="right">{t("Geçmiş bitince")}</Table.Th><Table.Th ta="right">{t("Büyüme / ay")}</Table.Th>
            <Table.Th ta="right">{t("Yıl")}</Table.Th><Table.Th w="30%">{t("Saklama sonunda")}</Table.Th>
          </Table.Tr>
        </Table.Thead>
        <Table.Tbody>
          {rows.map((g) => {
            const k = `${g.tenant_id}|${g.url}`;
            return [
              <Table.Tr key={k} style={{ cursor: "pointer" }} onClick={() => toggle(k)}>
                <Table.Td fw={500}>{open.has(k) ? "▾" : "▸"} {groupName(g)}</Table.Td>
                <Table.Td ta="right" className="num">{bytes(g.current_bytes)}</Table.Td>
                <Table.Td ta="right" className="num">{bytes(g.caught_up_bytes)}</Table.Td>
                <Table.Td ta="right" className="num">{g.monthly_bytes ? bytes(g.monthly_bytes) : "–"}</Table.Td>
                <Table.Td ta="right">{g.years}</Table.Td>
                <Table.Td>
                  <Group gap="xs" wrap="nowrap">
                    <Progress value={(g.projected_bytes / max) * 100} style={{ flex: 1 }} size={6} />
                    <Text size="sm" w={90} ta="right" className="num">{bytes(g.projected_bytes)}</Text>
                  </Group>
                </Table.Td>
              </Table.Tr>,
              ...(open.has(k) ? g.sources.map((p) => (
                <Table.Tr key={`${k}|${p.source_name}`}>
                  <Table.Td pl="xl" fz="xs">
                    {p.source_name}
                    {!p.growing && <Badge ml={6} size="xs" color="gray" variant="light">{t("yeni veri yok")}</Badge>}
                  </Table.Td>
                  <Table.Td ta="right" fz="xs" className="num">{bytes(p.current_bytes)}</Table.Td>
                  <Table.Td ta="right" fz="xs" className="num">{bytes(p.caught_up_bytes)}</Table.Td>
                  <Table.Td ta="right" fz="xs" className="num">{p.daily_bytes ? bytes(p.daily_bytes * 30) : "–"}</Table.Td>
                  <Table.Td ta="right" fz="xs">{g.years}</Table.Td>
                  <Table.Td ta="right" fz="xs" className="num">{p.projected_bytes ? bytes(p.projected_bytes) : "–"}</Table.Td>
                </Table.Tr>
              )) : []),
            ];
          })}
        </Table.Tbody>
      </Table>
    </Paper>
  );
}

// Rol → sabit renk ve ad (bir rol yoksa diğerlerinin rengi değişmez)
const ROLE_META: { role: string; label: string; color: string }[] = [
  { role: "web", label: "Web", color: "var(--series-1)" },
  { role: "scheduler", label: "Zamanlayıcı", color: "var(--series-2)" },
  { role: "worker:export", label: "Aktarım worker", color: "var(--series-3)" },
  { role: "worker:recompact", label: "Sıkıştırma worker", color: "var(--series-4)" },
];
const MB = 1024 ** 2;
const LEAK_MB_PER_DAY = 50;  // bundan hızlı ve en az 1 günlük veriyle büyüyen bellek uyarı alır

function Resources() {
  const [days, setDays] = useState("7");
  const q = useQuery({
    queryKey: ["resources", days], refetchInterval: 300_000,
    queryFn: () => api.get<ResourceSeries>(`/api/resources?days=${days}`),
  });
  const d = q.data;
  const roles = ROLE_META.filter((m) => d?.points.some((p) => p.role === m.role));
  const byAt = new Map<string, Record<string, number | string | null>>();
  for (const p of d?.points ?? []) {
    const row = byAt.get(p.at) ?? { at: dayjs(p.at).format(days === "1" ? "HH:mm" : "DD.MM HH:mm") };
    row[`mem:${p.role}`] = Math.round(p.anon / MB);
    row[`cpu:${p.role}`] = p.cpu;
    byAt.set(p.at, row);
  }
  const data = [...byAt.values()];
  const ticks = { tick: { fontFamily: "var(--mantine-font-family-monospace)", fontSize: 11, fill: "currentColor" } };
  return (
    <Paper withBorder p="md">
      <Group justify="space-between" mb={4}>
        <Text fw={600}>{t("Kaynak kullanımı")}</Text>
        <SegmentedControl size="xs" value={days} onChange={setDays}
          data={[{ value: "1", label: t("1 gün") }, { value: "7", label: t("7 gün") }, { value: "30", label: t("30 gün") }]} />
      </Group>
      <Text size="xs" c="dimmed" mb="sm">
        {t("Konteyner başına, saatlik ortalama. Bellek: süreçlerin kendi belleği (disk önbelleği hariç). CPU: bir çekirdeğin yüzdesi (8 çekirdek = %800).")}
      </Text>
      <ErrorAlert error={q.error} />
      {d && !data.length && <Text size="sm" c="dimmed">{t("Henüz örnek yok; konteynerler 5 dakikada bir ölçüm yazar.")}</Text>}
      {data.length > 0 && (
        <>
          <Group gap="lg" mb="sm">
            {roles.map((m) => {
              const tr = d!.trends.find((x) => x.role === m.role);
              const perDay = tr?.bytes_per_day != null ? tr.bytes_per_day / MB : null;
              const longEnough = tr ? dayjs().diff(dayjs(tr.since), "hour") >= 24 : false;
              const leak = perDay != null && longEnough && perDay > LEAK_MB_PER_DAY;
              return (
                <Group key={m.role} gap={6} wrap="nowrap">
                  <span className="sys-dot" style={{ background: m.color }} />
                  <Text size="sm">{t(m.label)}</Text>
                  {tr && <Text size="sm" className="num">{Math.round(tr.last_bytes / MB)} MB</Text>}
                  {perDay != null && longEnough && (
                    <Tooltip label={t("Şu anki konteynerin açılışından beri bellek eğilimi")}>
                      <Badge size="sm" variant="light" color={leak ? "orange" : "gray"}
                        leftSection={leak ? <IconAlertTriangle size={12} /> : undefined}>
                        {Math.abs(perDay) < 0.5 ? "±0" : `${perDay > 0 ? "+" : ""}${perDay.toLocaleString(intlLocale(), { maximumFractionDigits: 0 })}`} {t("MB/gün")}
                      </Badge>
                    </Tooltip>
                  )}
                </Group>
              );
            })}
          </Group>
          <SimpleGrid cols={{ base: 1, md: 2 }}>
            <div>
              <Text size="xs" c="dimmed" mb={4}>{t("Bellek (MB)")}</Text>
              <LineChart h={200} data={data} dataKey="at" withLegend={false} withDots={false} strokeWidth={2}
                curveType="monotone" gridAxis="y" tickLine="none" strokeDasharray="3 3" connectNulls
                series={roles.map((m) => ({ name: `mem:${m.role}`, label: t(m.label), color: m.color }))}
                valueFormatter={(v) => `${num(v)} MB`} xAxisProps={{ ...ticks, minTickGap: 40 }} yAxisProps={ticks} />
            </div>
            <div>
              <Text size="xs" c="dimmed" mb={4}>{t("CPU (% çekirdek)")}</Text>
              <LineChart h={200} data={data} dataKey="at" withLegend={false} withDots={false} strokeWidth={2}
                curveType="monotone" gridAxis="y" tickLine="none" strokeDasharray="3 3" connectNulls
                series={roles.map((m) => ({ name: `cpu:${m.role}`, label: t(m.label), color: m.color }))}
                valueFormatter={(v) => `%${v.toLocaleString(intlLocale(), { maximumFractionDigits: 1 })}`}
                xAxisProps={{ ...ticks, minTickGap: 40 }} yAxisProps={ticks} />
            </div>
          </SimpleGrid>
        </>
      )}
    </Paper>
  );
}

/** Zamanlayıcının ES başına ölçtüğü yük ve uyguladığı dilim sınırı (bkz. es2arc/es_load.py). */
function EsLoadCard() {
  const q = useQuery({ queryKey: ["es-load"], refetchInterval: 60_000, queryFn: () => api.get<EsLoad[]>("/api/es-load") });
  const state = (r: EsLoad) =>
    r.block ? { color: "red", label: r.status === "unreachable" ? t("ulaşılamıyor") : t("duraklatıldı") }
      : r.cap === 1 ? { color: "orange", label: t("yoğun") }
      : r.cap ? { color: "yellow", label: t("sakinleşiyor") }
      : { color: "teal", label: t("sakin") };
  return (
    <Paper withBorder p="md">
      <Text fw={600} mb={4}>{t("ES yükü")}</Text>
      <Text size="xs" c="dimmed" mb="sm">
        {t("Zamanlayıcı her dakika ölçer. Son 15 dakikada sigorta (circuit breaker) attıysa ya da heap ortalaması %85'i aştıysa aktarım tek dilime iner; 30 dakika sakin geçtikçe sınır iki katına çıkar. Cluster red ise yeni aktarım başlamaz. Mesai saati sınırı ayrıca geçerlidir.")}
      </Text>
      <ErrorAlert error={q.error} />
      {q.data && !q.data.length && <Text size="sm" c="dimmed">{t("Henüz ölçüm yok.")}</Text>}
      {!!q.data?.length && (
        <Table.ScrollContainer minWidth={640}>
          <Table striped highlightOnHover>
            <Table.Thead>
              <Table.Tr>
                <Table.Th>ES</Table.Th>
                <Table.Th>{t("Durum")}</Table.Th>
                <Table.Th>{t("Dilim sınırı")}</Table.Th>
                <Table.Th ta="right">Heap</Table.Th>
                <Table.Th ta="right">{t("Sigorta (24 saat)")}</Table.Th>
                <Table.Th>{t("Son ölçüm")}</Table.Th>
              </Table.Tr>
            </Table.Thead>
            <Table.Tbody>
              {q.data.map((r) => {
                const s = state(r);
                return (
                  <Table.Tr key={r.url}>
                    <Table.Td>
                      <Text size="sm" ff="monospace">{r.url}</Text>
                      <Text size="xs" c="dimmed">{r.tenants.join(", ")}</Text>
                    </Table.Td>
                    <Table.Td>
                      <Tooltip label={r.error || r.reason || ""} disabled={!r.error && !r.reason}>
                        <Badge color={s.color} variant="light">{s.label}</Badge>
                      </Tooltip>
                      {r.status && r.status !== "unreachable" && <Text size="xs" c="dimmed">cluster {r.status}</Text>}
                    </Table.Td>
                    <Table.Td>{r.block ? t("yeni aktarım yok") : r.cap ? t("en fazla {n}", { n: r.cap }) : t("sınırsız")}</Table.Td>
                    <Table.Td ta="right" className="num">{r.heap != null ? `%${r.heap}` : "–"}</Table.Td>
                    <Table.Td ta="right" className="num">{num(r.trips_24h)}</Table.Td>
                    <Table.Td>{r.at ? dateTime(r.at) : "–"}</Table.Td>
                  </Table.Tr>
                );
              })}
            </Table.Tbody>
          </Table>
        </Table.ScrollContainer>
      )}
    </Paper>
  );
}
