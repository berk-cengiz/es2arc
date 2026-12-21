import { useMemo, useState } from "react";
import { MonthPickerInput } from "@mantine/dates";
import { IconReportAnalytics } from "@tabler/icons-react";
import { useNavigate } from "react-router-dom";
import {
  Alert, Badge, Button, Drawer, Group, Paper, ScrollArea, SegmentedControl, SimpleGrid, Stack, Table, Text, Title, Tooltip,
} from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import dayjs from "dayjs";
import { api, qs, type Job, type JobDetail, type OverviewData, type SourceSummary } from "../api";
import { ErrorAlert, KeyValue, Stat, StatusBadge, useAlerts, useTenants } from "../components";
import { bytes, dateShort, dateTime, dayFormat, isoDay, num, statusLabel } from "../format";
import { t } from "../i18n";

/** Takvim hücresi: doğrulanmış günler arşiv boyutuna göre 4 kademeli ısı ölçeği, diğerleri durum işaretiyle. */
function dayAttrs(j: Job | undefined, max: number, inEs: boolean): { "data-level"?: number; "data-state"?: string } {
  if (!j) return inEs ? { "data-state": "pending" } : {};
  if (j.status === "verified") {
    if (!j.bytes_written) return { "data-state": "empty" };
    return { "data-level": Math.min(4, Math.max(1, Math.ceil((j.bytes_written / Math.max(1, max)) * 4))) };
  }
  if (j.status === "running" || j.status === "written") return { "data-state": "running" };
  return { "data-state": j.status };
}

export function StatusPage() {
  const summary = useQuery({ queryKey: ["summary"], queryFn: () => api.get<SourceSummary[]>("/api/summary") });
  const tenants = useTenants();
  const [sel, setSel] = useState<{ tenant: string; source: string } | null>(null);
  const [monthsChoice, setMonthsChoice] = useState<string | null>(null);

  const tenantName = (id: string) => tenants.data?.find((t) => t.id === id)?.name ?? id;
  const totals = (summary.data ?? []).reduce(
    (a, s) => ({ bytes: a.bytes + s.bytes, rows: a.rows + s.rows, days: a.days + s.verified_days, failed: a.failed + s.failed_days }),
    { bytes: 0, rows: 0, days: 0, failed: 0 },
  );
  const current = sel ?? (summary.data?.[0] ? { tenant: summary.data[0].tenant_id, source: summary.data[0].source_name } : null);
  // Seçilmemişse aralık kaynağın ilk arşiv gününü kapsasın; 2 yıldan eskiyse "Tümü".
  const firstDay = summary.data?.find((s) => s.tenant_id === current?.tenant && s.source_name === current?.source)?.first_day;
  const age = firstDay ? dayjs().subtract(1, "day").startOf("month").diff(dayjs(firstDay).startOf("month"), "month") + 1 : 0;
  const months = monthsChoice ?? (age > 24 ? "all" : age > 12 ? "24" : age > 3 ? "12" : "3");
  const monthCount = months === "all" ? Math.max(age, 1) : Number(months);

  return (
    <Stack>
      <Title order={3}>{t("Arşiv durumu")}</Title>
      <ErrorAlert error={summary.error} />
      <RiskAlert tenantName={tenantName} />
      <SimpleGrid cols={{ base: 2, md: 4 }}>
        <Stat label={t("Arşiv boyutu")} value={bytes(totals.bytes)} />
        <Stat label={t("Kayıt")} value={num(totals.rows)} />
        <Stat label={t("Doğrulanmış gün")} value={num(totals.days)} />
        <Stat label={t("Hatalı gün")} value={num(totals.failed)} color={totals.failed ? "red" : undefined} />
      </SimpleGrid>

      <Paper withBorder>
        <ScrollArea type="auto">
          <Table highlightOnHover verticalSpacing="xs">
            <Table.Thead>
              <Table.Tr>
                <Table.Th>{t("Proje")}</Table.Th><Table.Th>{t("Kaynak")}</Table.Th><Table.Th>{t("İlk gün")}</Table.Th><Table.Th>{t("Son gün")}</Table.Th>
                <Table.Th ta="right">{t("Doğrulanmış")}</Table.Th><Table.Th ta="right">{t("Kilitli")}</Table.Th><Table.Th ta="right">{t("Hatalı")}</Table.Th>
                <Table.Th ta="right">{t("Kayıt")}</Table.Th><Table.Th ta="right">{t("Boyut")}</Table.Th>
              </Table.Tr>
            </Table.Thead>
            <Table.Tbody>
              {(summary.data ?? []).map((s) => {
                const active = current?.tenant === s.tenant_id && current?.source === s.source_name;
                return (
                  <Table.Tr key={`${s.tenant_id}/${s.source_name}`} className="result-row"
                    bg={active ? "var(--mantine-primary-color-light)" : undefined}
                    onClick={() => setSel({ tenant: s.tenant_id, source: s.source_name })}>
                    <Table.Td>{tenantName(s.tenant_id)}</Table.Td>
                    <Table.Td>{s.source_name}</Table.Td>
                    <Table.Td>{dateShort(s.first_day)}</Table.Td>
                    <Table.Td>{dateShort(s.last_day)}</Table.Td>
                    <Table.Td ta="right">{num(s.verified_days)}</Table.Td>
                    <Table.Td ta="right">{num(s.locked_days)}</Table.Td>
                    <Table.Td ta="right">{s.failed_days ? <Badge color="red" variant="light">{s.failed_days}</Badge> : 0}</Table.Td>
                    <Table.Td ta="right">{num(s.rows)}</Table.Td>
                    <Table.Td ta="right">{bytes(s.bytes)}</Table.Td>
                  </Table.Tr>
                );
              })}
              {summary.data?.length === 0 && (
                <Table.Tr><Table.Td colSpan={9}><Text c="dimmed">{t("Henüz tanımlı kaynak yok.")}</Text></Table.Td></Table.Tr>
              )}
            </Table.Tbody>
          </Table>
        </ScrollArea>
      </Paper>

      {current && (
        <Paper withBorder p="md">
          <Group justify="space-between" mb="sm">
            <Text fw={600}>{tenantName(current.tenant)} / {current.source} — {t("günlük durum")}</Text>
            <Group gap="xs">
              <ReportPicker tenant={current.tenant} source={current.source} />
              <SegmentedControl size="xs" value={months} onChange={setMonthsChoice}
                data={[{ value: "3", label: t("3 ay") }, { value: "12", label: t("1 yıl") }, { value: "24", label: t("2 yıl") },
                  ...(age > 24 ? [{ value: "all", label: t("Tümü") }] : [])]} />
            </Group>
          </Group>
          <Calendar tenant={current.tenant} source={current.source} months={monthCount} />
        </Paper>
      )}
    </Stack>
  );
}

function RiskAlert({ tenantName }: { tenantName: (id: string) => string }) {
  const alerts = useAlerts();
  const rows = alerts.data ?? [];
  if (!rows.length) return null;
  const groups = new Map<string, typeof rows>();
  rows.forEach((r) => {
    const k = `${r.tenant_id}/${r.source_name}`;
    groups.set(k, [...(groups.get(k) ?? []), r]);
  });
  return (
    <Alert color="red" title={t("{n} gün arşivlenmeden ES'ten silinmek üzere", { n: rows.length })}>
      <Stack gap={2}>
        {[...groups.values()].map((g) => {
          const soonest = g.reduce((a, b) => (a.days_left < b.days_left ? a : b));
          return (
            <Text key={`${g[0].tenant_id}/${g[0].source_name}`} size="sm">
              <b>{tenantName(g[0].tenant_id)} / {g[0].source_name}</b>: {t("{n} gün", { n: g.length })}
              {g.some((r) => r.es_count != null) && ` (${t("{n} kayıt", { n: num(g.reduce((a, r) => a + (r.es_count ?? 0), 0)) })})`}
              {" "}({dateShort(g[0].day)} – {dateShort(g[g.length - 1].day)}),{" "}
              {soonest.days_left <= 0 ? t("ilki bugün silinecek") : t("ilki {n} gün sonra silinecek", { n: soonest.days_left })}
              {!g[0].scheduled && ` · ${t("otomatik arşivleme kapalı")}`}
              {g.some((r) => r.es_count == null) && ` · ${t("ES'e ulaşılamadı, kontrol edilemedi")}`}
            </Text>
          );
        })}
        <Text size="xs" c="dimmed">
          {t("Yalnızca ES'te verisi olan günler sayılır. ES bu veriyi silmiyorsa projede \"ES bu veriyi siliyor (ILM)\" ayarını kapatın; günler İşler ekranından elle de aktarılabilir.")}
        </Text>
      </Stack>
    </Alert>
  );
}

function Calendar({ tenant, source, months }: { tenant: string; source: string; months: number }) {
  const end = dayjs().subtract(1, "day");
  const start = end.subtract(months - 1, "month").startOf("month");
  const jobs = useQuery({
    queryKey: ["calendar", tenant, source, months],
    queryFn: () => api.get<Job[]>("/api/calendar" + qs({ tenant, source, date_from: isoDay(start.toDate()), date_to: isoDay(end.toDate()) })),
  });
  const esDays = useQuery({
    queryKey: ["es-days", tenant, source],
    queryFn: () => api.get<Record<string, number>>("/api/es-days" + qs({ tenant, source })),
  });
  const [jobId, setJobId] = useState<number | null>(null);
  const byDay = useMemo(() => new Map((jobs.data ?? []).map((j) => [j.day, j])), [jobs.data]);
  // Verinin ilk günü (ES'ten silinmiş, arşivdeki günler dahil) ve ES'teki son veri günü işaretlenir
  const overview = useQuery({ queryKey: ["overview"], queryFn: () => api.get<OverviewData>("/api/overview") });
  const esEdges = useMemo(() => {
    const keys = Object.keys(esDays.data ?? {}).sort();
    const f = overview.data?.freshness.find((x) => x.tenant_id === tenant && x.source_name === source);
    return { first: f?.data_first_day ?? keys[0], last: f?.es_data_last_day ?? keys[keys.length - 1] };
  }, [esDays.data, overview.data, tenant, source]);
  const maxBytes = useMemo(() => Math.max(0, ...(jobs.data ?? []).filter((j) => j.status === "verified").map((j) => j.bytes_written ?? 0)), [jobs.data]);

  const monthList = Array.from({ length: months }, (_, i) => start.add(i, "month"));
  return (
    <Stack gap="sm">
      <ErrorAlert error={jobs.error} />
      <Group gap="lg" align="flex-start">
        {monthList.map((m) => {
          const offset = (m.day() + 6) % 7; // pazartesi başlangıç
          const days = m.daysInMonth();
          return (
            <Stack key={m.format("YYYY-MM")} gap={4}>
              <div className="kicker">{m.format("MMM YYYY")}</div>
              <div className="cal-month">
                {Array.from({ length: offset }, (_, i) => <div key={`b${i}`} className="cal-day blank" />)}
                {Array.from({ length: days }, (_, i) => {
                  const d = m.date(i + 1);
                  const key = d.format("YYYY-MM-DD");
                  if (d.isAfter(end, "day")) return <div key={key} className="cal-day blank" />;
                  const j = byDay.get(key);
                  const edge = key === esEdges.first ? "first" : key === esEdges.last ? "last" : undefined;
                  const edgeNote = edge === "first" ? ` · ${t("verinin ilk günü")}` : edge === "last" ? ` · ${t("ES'teki son veri günü")}` : "";
                  const label = (j
                    ? `${d.format(dayFormat())}: ${statusLabel(j.status)} · ${t("{n} kayıt", { n: num(j.rows_written) })} · ${bytes(j.bytes_written)}${j.locked_until ? ` · ${t("kilitli ({d})", { d: dateShort(j.locked_until) })}` : ""}`
                    : esDays.data?.[key]
                      ? `${d.format(dayFormat())}: ${t("ES'te var, henüz arşivlenmedi ({n} kayıt)", { n: num(esDays.data[key]) })}`
                      : `${d.format(dayFormat())}: ${t("ES'te veri yok")}`) + edgeNote;
                  return (
                    <Tooltip key={key} label={label} openDelay={150}>
                      <div className="cal-day" data-edge={edge} {...dayAttrs(j, maxBytes, !!esDays.data?.[key])} onClick={() => j && setJobId(j.id)} />
                    </Tooltip>
                  );
                })}
              </div>
            </Stack>
          );
        })}
      </Group>
      <Group gap="lg">
        <Group gap={6}>
          <Text size="xs" c="dimmed">{t("az")}</Text>
          {[1, 2, 3, 4].map((l) => <div key={l} className="cal-day" data-level={l} style={{ cursor: "default" }} />)}
          <Text size="xs" c="dimmed">{t("çok")}</Text>
          <Text size="xs">{t("doğrulandı (boyuta göre)")}</Text>
        </Group>
        {["empty", "running", "failed"].map((k) => (
          <Group key={k} gap={6}><div className="cal-day" data-state={k} style={{ cursor: "default" }} /><Text size="xs">{statusLabel(k)}</Text></Group>
        ))}
        <Group gap={6}><div className="cal-day" data-state="pending" style={{ cursor: "default" }} /><Text size="xs">{t("ES'te var, arşivlenmemiş")}</Text></Group>
        <Group gap={6}><div className="cal-day" style={{ cursor: "default" }} /><Text size="xs">{t("ES'te veri yok")}</Text></Group>
        <Group gap={6}><div className="cal-day" data-level={2} data-edge="first" style={{ cursor: "default" }} /><Text size="xs">{t("Verinin ilk / son günü")}</Text></Group>
      </Group>
      <JobDrawer jobId={jobId} onClose={() => setJobId(null)} />
    </Stack>
  );
}

export function JobDrawer({ jobId, onClose }: { jobId: number | null; onClose: () => void }) {
  const q = useQuery({
    queryKey: ["job", jobId],
    enabled: jobId !== null,
    queryFn: () => api.get<JobDetail>(`/api/jobs/${jobId}`),
  });
  const d = q.data;
  const m = d?.manifest;
  const blobs = m?.blobs as { noted?: number; chars_removed?: number; by_kind?: Record<string, number>; policy?: { mode: string } } | undefined;
  const history = (m?.history ?? []) as { generation: number; bytes: number; compression?: { level: number } | null }[];

  return (
    <Drawer opened={jobId !== null} onClose={onClose} position="right" size="lg"
      title={<Title order={4}>{d ? `${d.job.source_name} · ${dateShort(d.job.day)}` : t("Gün ayrıntısı")}</Title>}>
      <ErrorAlert error={q.error} />
      {d && (
        <Stack>
          <KeyValue rows={[
            [t("Durum"), <StatusBadge status={d.job.status} />],
            [t("ES kayıt sayısı"), num(d.job.es_count)],
            [t("Arşivlenen kayıt"), num(d.job.rows_written)],
            [t("Arşiv boyutu"), bytes(d.job.bytes_written)],
            [t("Bitiş"), dateTime(d.job.finished_at)],
            [t("Doğrulama"), dateTime(d.job.verified_at)],
            [t("WORM kilidi"), m?.lock ? `${m.lock.mode === "compliance" ? "compliance" : "governance"} · ${t("{d} tarihine kadar", { d: dateShort(m.lock.until) })}` : t("yok")],
            ...(d.job.error ? [[t("Hata"), <Text c="red" size="sm">{d.job.error}</Text>] as [string, React.ReactNode]] : []),
          ]} />
          {d.manifest_error && <ErrorAlert error={new Error(t("manifest okunamadı: {e}", { e: d.manifest_error }))} />}
          {m && (
            <>
              <Title order={5}>Manifest</Title>
              <KeyValue rows={[
                [t("Sıkıştırma"), m.compression ? `zstd ${m.compression.level}` : "zstd 9"],
                [t("Sıralama"), (m.sort_by ?? ["src_ip", "user", "ts"]).join(", ")],
                [t("Nesil"), m.generation ?? 0],
                [t("Belge politikası"), blobs?.policy?.mode === "keep" ? t("olduğu gibi") : blobs?.policy ? t("nota çevir") : "–"],
                [t("Nota çevrilen belge"), blobs?.noted != null ? t("{n} ({b} çıkarıldı)", { n: num(blobs.noted), b: bytes(blobs.chars_removed) }) : "–"],
                [t("Türler"), blobs?.by_kind ? Object.entries(blobs.by_kind).map(([k, v]) => `${k}: ${num(v)}`).join(", ") : "–"],
                [t("Önceki nesiller"), history.length ? history.map((h) => `${h.generation}: ${bytes(h.bytes)}${h.compression ? ` (zstd ${h.compression.level})` : ""}`).join(" → ") : "–"],
              ]} />
            </>
          )}
          <Title order={5}>{t("Dosyalar")} ({d.files.length})</Title>
          <ScrollArea h={300} type="auto">
            <Table fz="xs" verticalSpacing={2}>
              <Table.Thead><Table.Tr><Table.Th>{t("Dosya")}</Table.Th><Table.Th ta="right">{t("Kayıt")}</Table.Th><Table.Th ta="right">{t("Boyut")}</Table.Th></Table.Tr></Table.Thead>
              <Table.Tbody>
                {d.files.map((f) => (
                  <Table.Tr key={f.path}>
                    <Table.Td className="mono">{f.path.split("/").pop()}</Table.Td>
                    <Table.Td ta="right">{num(f.rows)}</Table.Td>
                    <Table.Td ta="right">{bytes(f.bytes)}</Table.Td>
                  </Table.Tr>
                ))}
              </Table.Tbody>
            </Table>
          </ScrollArea>
        </Stack>
      )}
    </Drawer>
  );
}

/** Ay seçip aylık bütünlük raporunu açar. */
function ReportPicker({ tenant, source }: { tenant: string; source: string }) {
  const navigate = useNavigate();
  const [month, setMonth] = useState<Date | null>(null);
  return (
    <Group gap={4}>
      <MonthPickerInput size="xs" w={130} placeholder={t("Ay seçin")} value={month} onChange={setMonth}
        maxDate={new Date()} valueFormat="MMM YYYY" />
      <Button size="xs" variant="light" leftSection={<IconReportAnalytics size={14} />} disabled={!month}
        onClick={() => navigate(`/reports/integrity?tenant=${encodeURIComponent(tenant)}&source=${encodeURIComponent(source)}&month=${dayjs(month).format("YYYY-MM")}`)}>
        {t("Bütünlük raporu")}
      </Button>
    </Group>
  );
}
