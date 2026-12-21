import { Alert, Badge, Code, Group, Pagination, Paper, Select, Table, Text, Tooltip } from "@mantine/core";
import { useLocalStorage } from "@mantine/hooks";
import { useEffect, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import {
  IconAlertTriangle, IconBan, IconCheck, IconCircleDashed, IconClock, IconLock, IconPlayerPause, IconPlayerPlay,
  IconPlayerStop, IconX, type Icon,
} from "@tabler/icons-react";
import { api, type RiskDay, type TenantSummary } from "./api";
import { STATUS_COLORS, num, statusLabel } from "./format";
import { intlLocale, t } from "./i18n";

export function useTenants() {
  return useQuery({ queryKey: ["tenants"], queryFn: () => api.get<TenantSummary[]>("/api/tenants") });
}

export function useAlerts() {
  return useQuery({ queryKey: ["alerts"], queryFn: () => api.get<RiskDay[]>("/api/alerts"), refetchInterval: 300_000 });
}

// Durum rengi hiçbir zaman tek başına anlam taşımaz: her durumun ikonu ve yazısı da var.
const STATUS_ICONS: Record<string, Icon> = {
  verified: IconCheck, expired: IconClock, ok: IconCheck, done: IconCheck, locked: IconLock, empty: IconCircleDashed, skipped: IconCircleDashed,
  running: IconPlayerPlay, written: IconPlayerPlay, queued: IconClock,
  failed: IconX, cancelled: IconBan, paused: IconPlayerPause, aborted: IconPlayerStop,
};

export function StatusBadge({ status }: { status: string }) {
  const Ico = STATUS_ICONS[status] ?? IconAlertTriangle;
  return (
    <Badge color={STATUS_COLORS[status] ?? "gray"} variant="light"
      leftSection={<Ico size={12} stroke={2.4} />}>
      {statusLabel(status)}
    </Badge>
  );
}

/** Özet kartı: küçük başlık, mono büyük değer (birim ayrı), isteğe bağlı açıklama. */
export function Stat({ label, value, unit, hint, color }: {
  label: string; value: string; unit?: string; hint?: string; color?: string;
}) {
  // "18,85 GB" gibi değerlerde birim küçük yazılır
  const m = unit ? null : /^([\d.,]+) (\S+)$/.exec(value);
  return (
    <Paper withBorder p="md" className="stat-card">
      <div className="kicker">{label}</div>
      <Text className="stat-value" c={color}>{m ? m[1] : value}{(unit ?? m?.[2]) && <small>{unit ?? m?.[2]}</small>}</Text>
      {hint && <Text size="xs" c="dimmed" mt={2}>{hint}</Text>}
    </Paper>
  );
}

export function ErrorAlert({ error }: { error: unknown }) {
  if (!error) return null;
  return <Alert color="red" title={t("Hata")}>{(error as Error).message}</Alert>;
}

/** Tenant + kaynak seçimi. allSources=true ise "Tüm kaynaklar" seçeneği olur. */
export function TenantSourcePicker(props: {
  tenant: string | null;
  source: string | null;
  onChange: (tenant: string | null, source: string | null) => void;
  allSources?: boolean;
  required?: boolean;
}) {
  const tenants = useTenants();
  const current = tenants.data?.find((t) => t.id === props.tenant);
  // Tek proje varsa seçmeyi beklemeden onu seç
  const only = tenants.data?.length === 1 ? tenants.data[0] : null;
  useEffect(() => {
    if (only && !props.tenant) props.onChange(only.id, props.allSources ? "" : (only.source_names[0] ?? null));
  }, [only, props.tenant]);  // eslint-disable-line react-hooks/exhaustive-deps
  const sourceOptions = [
    ...(props.allSources ? [{ value: "", label: t("Tüm kaynaklar") }] : []),
    ...(current?.source_names ?? []).map((s) => ({ value: s, label: s })),
  ];
  return (
    <Group grow align="flex-end">
      <Select
        label={t("Proje (tenant)")}
        aria-label={t("Proje (tenant)")}
        placeholder={tenants.isLoading ? t("yükleniyor…") : t("seçin")}
        data={(tenants.data ?? []).map((t) => ({ value: t.id, label: `${t.name} (${t.id})` }))}
        value={props.tenant}
        onChange={(v) => {
          const t = tenants.data?.find((x) => x.id === v);
          const first = props.allSources ? "" : (t?.source_names[0] ?? null);
          props.onChange(v, first);
        }}
        required={props.required}
        searchable
        allowDeselect={false}
      />
      <Select
        label={t("Kaynak")}
        aria-label={t("Kaynak")}
        data={sourceOptions}
        value={props.source ?? ""}
        onChange={(v) => props.onChange(props.tenant, v || (props.allSources ? "" : null))}
        disabled={!current}
        required={props.required}
        allowDeselect={false}
      />
    </Group>
  );
}

const BLOB_RE = /(\{\{blob:[0-9a-f]{64}:\d+:[a-z0-9]+\}\})/g;

/** Metindeki {{blob:...}} notlarını vurgular, üzerine gelince açıklama gösterir. */
export function WithBlobNotes({ text }: { text: string }) {
  const parts = text.split(BLOB_RE);
  return (
    <>
      {parts.map((p, i) => {
        if (i % 2 === 0) return p;
        const [, hash, size, kind] = p.slice(2, -2).split(":");
        return (
          <Tooltip key={i} multiline w={340} withArrow
            label={t("Gömülü belge ({kind}, {size} bayt) arşivde nota çevrildi. SHA-256: {hash}", { kind, size: Number(size).toLocaleString(intlLocale()), hash })}>
            <span className="blob-note">{p}</span>
          </Tooltip>
        );
      })}
    </>
  );
}

export function JsonView({ value }: { value: unknown }) {
  const text = typeof value === "string" ? value : JSON.stringify(value, null, 2);
  return (
    <pre className="json-view">
      <WithBlobNotes text={text ?? ""} />
    </pre>
  );
}

export function KeyValue({ rows }: { rows: [string, React.ReactNode][] }) {
  return (
    <Table withRowBorders={false} verticalSpacing={4}>
      <Table.Tbody>
        {rows.map(([k, v]) => (
          <Table.Tr key={k}>
            <Table.Td w={170}><Text size="sm" c="dimmed">{k}</Text></Table.Td>
            <Table.Td><Text size="sm" component="div">{v ?? "–"}</Text></Table.Td>
          </Table.Tr>
        ))}
      </Table.Tbody>
    </Table>
  );
}

export const Mono = ({ children }: { children: React.ReactNode }) => <Code>{children}</Code>;

const PAGE_SIZES = ["25", "50", "100"];

/** Sayfalı liste durumu. key: sayfa başına satır tercihinin saklandığı ad. */
export function usePaging(key: string) {
  const [size, setSize] = useLocalStorage({ key: `es2arc-page-size-${key}`, defaultValue: 50 });
  const [page, setPage] = useState(1);
  return { page, setPage, size, setSize, offset: (page - 1) * size };
}

export function Pager({ paging, total }: { paging: ReturnType<typeof usePaging>; total: number }) {
  const { page, setPage, size, setSize } = paging;
  const pages = Math.max(1, Math.ceil(total / size));
  const from = total ? (page - 1) * size + 1 : 0;
  const to = Math.min(total, page * size);
  return (
    <Group justify="space-between" p="sm" gap="sm">
      <Text size="sm" c="dimmed"><span className="num">{num(from)}–{num(to)}</span> / <span className="num">{num(total)}</span></Text>
      <Group gap="sm">
        <Pagination size="sm" total={pages} value={Math.min(page, pages)} onChange={setPage} siblings={1} boundaries={1} />
        <Select size="xs" w={110} data={PAGE_SIZES.map((v) => ({ value: v, label: t("{n} / sayfa", { n: v }) }))}
          value={String(size)} onChange={(v) => { setSize(Number(v) || 50); setPage(1); }} allowDeselect={false} />
      </Group>
    </Group>
  );
}
