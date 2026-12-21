import { Alert, Badge, Button, Group, Paper, ScrollArea, SimpleGrid, Stack, Table, Text, Title } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { useMutation, useQuery } from "@tanstack/react-query";
import { IconDownload, IconPrinter } from "@tabler/icons-react";
import dayjs from "dayjs";
import { useSearchParams } from "react-router-dom";
import { api, download, type IntegrityReport, type IntegrityRow } from "../api";
import { ErrorAlert, Stat } from "../components";
import { bytes, dateShort, dateTime, num } from "../format";
import { t } from "../i18n";

const STATES: Record<string, { label: string; color: string }> = {
  verified: { label: "doğrulandı", color: "teal" },
  empty: { label: "boş gün", color: "gray" },
  failed: { label: "hatalı", color: "red" },
  running: { label: "çalışıyor", color: "blue" },
  written: { label: "yazıldı", color: "blue" },
  not_archived: { label: "arşivlenmemiş", color: "orange" },
  no_data: { label: "ES'te veri yok", color: "gray" },
  future: { label: "gelecek", color: "gray" },
  unknown: { label: "arşivde yok", color: "gray" },
};

/** Aylık bütünlük raporu: ekranda görüntülenir, yazdırılır (PDF) ya da CSV indirilir. */
export function IntegrityReportPage() {
  const [params] = useSearchParams();
  const body = { tenant: params.get("tenant"), source: params.get("source"), month: params.get("month") };
  const q = useQuery({
    queryKey: ["integrity", body],
    enabled: !!(body.tenant && body.source && body.month),
    queryFn: () => api.post<IntegrityReport>("/api/reports/integrity", body),
  });
  const csv = useMutation({
    mutationFn: () => download("/api/reports/integrity", { ...body, format: "csv" }),
    onError: (e) => notifications.show({ color: "red", message: (e as Error).message }),
  });
  const r = q.data;
  const s = r?.summary;
  return (
    <Stack>
      <Group justify="space-between" className="no-print">
        <Title order={3}>{t("Bütünlük raporu")}</Title>
        <Group gap="xs">
          <Button variant="default" leftSection={<IconDownload size={16} />} loading={csv.isPending} disabled={!r}
            onClick={() => csv.mutate()}>{t("CSV indir")}</Button>
          <Button leftSection={<IconPrinter size={16} />} disabled={!r} onClick={() => window.print()}>{t("Yazdır / PDF")}</Button>
        </Group>
      </Group>
      <ErrorAlert error={q.error} />
      {q.isLoading && <Text c="dimmed">{t("Yükleniyor…")}</Text>}
      {r && s && (
        <>
          <div>
            <Title order={4}>{r.tenant_name} / {r.source} — {dayjs(r.month + "-01").format("MMMM YYYY")}</Title>
            <Text size="sm" c="dimmed">
              {t("Oluşturma: {at} · WORM: {lock} · saklama {y} yıl · bucket {b}", {
                at: dateTime(r.generated_at), lock: r.lock_policy, y: r.archive_years, b: r.bucket })}
            </Text>
          </div>
          <Alert color={s.complete ? "teal" : "orange"} variant="light"
            title={s.complete ? t("Ay eksiksiz arşivlenmiş") : t("Ay eksik ya da sorunlu")}>
            {s.complete
              ? (r.lock_policy === "none" ? t("Verisi olan her gün arşivde ve kayıt sayıları ES ile tutuyor.")
                : t("Verisi olan her gün arşivde, kayıt sayıları ES ile tutuyor ve günler WORM ile kilitli."))
              : t("Aşağıdaki tabloda turuncu / kırmızı işaretli günlere bakın.")}
            {!r.es_known && <><br />{t("Bu ay için ES indeks bilgisi yok (indeks silinmiş ya da ES bakımı yenilenmemiş); arşivde olmayan günlerin ES'te verisi olup olmadığı bilinmiyor.")}</>}
          </Alert>
          <SimpleGrid cols={{ base: 2, md: 6 }}>
            <Stat label={t("Verisi olan gün")} value={num(s.days_with_data)} />
            <Stat label={t("Doğrulanmış")} value={num(s.verified)} />
            <Stat label={t("Kilitli")} value={num(s.locked)} />
            <Stat label={t("SHA-256 doğrulanmış")} value={num(s.deep_ok)} color={s.deep_failed ? "red" : undefined}
              hint={s.deep_failed ? t("{n} başarısız", { n: s.deep_failed }) : undefined} />
            <Stat label={t("Kayıt")} value={num(s.rows)} />
            <Stat label={t("Arşiv boyutu")} value={bytes(s.bytes)} />
          </SimpleGrid>
          <Paper withBorder>
            <ScrollArea type="auto">
              <Table className="report-table" striped verticalSpacing={4}>
                <Table.Thead>
                  <Table.Tr>
                    <Table.Th>{t("Gün")}</Table.Th><Table.Th>{t("Durum")}</Table.Th>
                    <Table.Th ta="right">{t("ES kayıt")}</Table.Th><Table.Th ta="right">{t("Arşiv kayıt")}</Table.Th>
                    <Table.Th ta="right">{t("Dosya")}</Table.Th><Table.Th ta="right">{t("Boyut")}</Table.Th>
                    <Table.Th>{t("Doğrulama")}</Table.Th><Table.Th>{t("SHA-256")}</Table.Th><Table.Th>{t("WORM kilidi")}</Table.Th>
                  </Table.Tr>
                </Table.Thead>
                <Table.Tbody>{r.rows.map((x) => <ReportRow key={x.day} x={x} />)}</Table.Tbody>
              </Table>
            </ScrollArea>
          </Paper>
          <Text size="xs" c="dimmed">
            {t("Doğrulama: aktarım ve sıkıştırma sonrası dosya ve kayıt sayısı kontrolü. SHA-256: dosyaların içeriğinin manifestteki özetle birebir karşılaştırılması (haftalık derin doğrulama).")}
          </Text>
        </>
      )}
    </Stack>
  );
}

function ReportRow({ x }: { x: IntegrityRow }) {
  const st = STATES[x.state] ?? { label: x.state, color: "gray" };
  const quiet = x.state === "no_data" || x.state === "future" || x.state === "unknown";
  return (
    <Table.Tr style={quiet ? { opacity: 0.55 } : undefined}>
      <Table.Td className="num">{dateShort(x.day)}</Table.Td>
      <Table.Td>
        <Badge size="sm" variant="light" color={st.color}>{t(st.label)}</Badge>
        {x.error && <Text size="xs" c="red" title={x.error} style={{ maxWidth: 260, overflow: "hidden", textOverflow: "ellipsis" }}>{x.error}</Text>}
      </Table.Td>
      <Table.Td ta="right">{x.es_count != null ? num(x.es_count) : "–"}</Table.Td>
      <Table.Td ta="right" c={x.rows_match === false ? "red" : undefined}>{x.rows != null ? num(x.rows) : "–"}</Table.Td>
      <Table.Td ta="right">{x.files ?? "–"}</Table.Td>
      <Table.Td ta="right">{x.bytes != null ? bytes(x.bytes) : "–"}</Table.Td>
      <Table.Td className="num">{x.verified_at ? dateTime(x.verified_at) : "–"}</Table.Td>
      <Table.Td>
        {x.deep_result
          ? <Badge size="sm" variant="light" color={x.deep_result === "ok" ? "teal" : "red"}>
              {x.deep_result === "ok" ? t("tamam") : t("hatalı")} · {dateShort(x.deep_verified_at)}
            </Badge>
          : "–"}
      </Table.Td>
      <Table.Td className="num">{x.locked_until ? `${x.lock_mode ?? ""} · ${dateShort(x.locked_until)}` : "–"}</Table.Td>
    </Table.Tr>
  );
}
