import { useState } from "react";
import { Badge, Code, Group, Paper, ScrollArea, Select, Stack, Table, Tabs, Text, TextInput, Title, Tooltip } from "@mantine/core";
import { DatePickerInput } from "@mantine/dates";
import { useDebouncedValue } from "@mantine/hooks";
import { useQuery } from "@tanstack/react-query";
import { api, qs, type Activity, type Page, type SearchAudit } from "../api";
import { ErrorAlert, Pager, usePaging, useTenants } from "../components";
import { dateTime, dayFormat, duration, isoDay, num } from "../format";
import { t } from "../i18n";

const ACTION_LABELS: Record<string, string> = {
  login: "giriş", login_failed: "hatalı giriş", search_export: "CSV indirme", task_create: "iş başlatma",
  task_cancel: "iş iptali", task_delete: "iş silme", task_pause: "iş duraklatma", task_resume: "iş devamı",
  task_abort: "iş durdurma", task_retry: "iş tekrar deneme", queue_pause: "tümünü duraklat", queue_resume: "tümünü sürdür", tenant_create: "proje ekleme", tenant_update: "proje değişikliği",
  user_create: "kullanıcı ekleme", user_update: "kullanıcı değişikliği",
};

export function AuditPage() {
  return (
    <Stack>
      <Title order={3}>{t("Denetim kayıtları")}</Title>
      <Tabs defaultValue="searches" keepMounted={false}>
        <Tabs.List>
          <Tabs.Tab value="searches">{t("Aramalar")}</Tabs.Tab>
          <Tabs.Tab value="activity">{t("Yönetim işlemleri")}</Tabs.Tab>
        </Tabs.List>
        <Tabs.Panel value="searches" pt="md"><Searches /></Tabs.Panel>
        <Tabs.Panel value="activity" pt="md"><ActivityLog /></Tabs.Panel>
      </Tabs>
    </Stack>
  );
}

function Searches() {
  const tenants = useTenants();
  const [actor, setActor] = useState("");
  const [tenant, setTenant] = useState<string | null>(null);
  const [range, setRange] = useState<[Date | null, Date | null]>([null, null]);
  const [debouncedActor] = useDebouncedValue(actor, 400);
  const paging = usePaging("audit-searches");
  const q = useQuery({
    queryKey: ["audit-searches", debouncedActor, tenant, range[0]?.getTime(), range[1]?.getTime(), paging.size, paging.offset],
    queryFn: () => api.get<Page<SearchAudit>>("/api/audit/searches" + qs({
      actor: debouncedActor.trim(), tenant,
      date_from: range[0] ? isoDay(range[0]) : null, date_to: range[1] ? isoDay(range[1]) : range[0] ? isoDay(range[0]) : null,
      limit: paging.size, offset: paging.offset,
    })),
    placeholderData: (prev) => prev,
  });
  return (
    <Stack>
      <Group grow>
        <TextInput label={t("Kişi")} value={actor} onChange={(e) => { setActor(e.currentTarget.value); paging.setPage(1); }} />
        <Select label={t("Proje")} clearable value={tenant} onChange={(v) => { setTenant(v); paging.setPage(1); }}
          data={(tenants.data ?? []).map((t) => ({ value: t.id, label: t.name }))} />
        <DatePickerInput type="range" label={t("Tarih")} clearable value={range} onChange={(v) => { setRange(v); paging.setPage(1); }}
          valueFormat={dayFormat()} allowSingleDateInRange />
      </Group>
      <ErrorAlert error={q.error} />
      <Paper withBorder>
        <ScrollArea.Autosize mah="calc(100vh - 380px)" mih={200} type="auto">
          <Table stickyHeader fz="sm" verticalSpacing={4}>
            <Table.Thead><Table.Tr><Table.Th>{t("Zaman")}</Table.Th><Table.Th>{t("Kişi")}</Table.Th><Table.Th>{t("Proje")}</Table.Th><Table.Th>{t("Sorgu")}</Table.Th><Table.Th ta="right">{t("Sonuç")}</Table.Th><Table.Th ta="right">{t("Süre")}</Table.Th></Table.Tr></Table.Thead>
            <Table.Tbody>
              {(q.data?.items ?? []).map((a) => (
                <Table.Tr key={a.id}>
                  <Table.Td style={{ whiteSpace: "nowrap" }}>{dateTime(a.at)}</Table.Td>
                  <Table.Td>{a.actor}</Table.Td>
                  <Table.Td>{a.tenant_id}</Table.Td>
                  <Table.Td>
                    <Tooltip label={<Code block>{a.query}</Code>} multiline w={600} openDelay={300}>
                      <Text size="xs" className="mono cell-ellipsis">{a.query}</Text>
                    </Tooltip>
                  </Table.Td>
                  <Table.Td ta="right">{a.error ? <Badge color="red" variant="light">{t("hata")}</Badge> : num(a.rows)}</Table.Td>
                  <Table.Td ta="right" style={{ whiteSpace: "nowrap" }}>{a.duration_ms == null ? "–" : duration(a.duration_ms / 1000)}</Table.Td>
                </Table.Tr>
              ))}
            </Table.Tbody>
          </Table>
        </ScrollArea.Autosize>
        {q.data && <Pager paging={paging} total={q.data.total} />}
      </Paper>
    </Stack>
  );
}

function ActivityLog() {
  const paging = usePaging("audit-activity");
  const q = useQuery({
    queryKey: ["audit-activity", paging.size, paging.offset],
    queryFn: () => api.get<Page<Activity>>(`/api/audit/activity?limit=${paging.size}&offset=${paging.offset}`),
    placeholderData: (prev) => prev,
  });
  return (
    <Paper withBorder>
      <ErrorAlert error={q.error} />
      <ScrollArea.Autosize mah="calc(100vh - 310px)" mih={200} type="auto">
        <Table stickyHeader fz="sm" verticalSpacing={4}>
          <Table.Thead><Table.Tr><Table.Th>{t("Zaman")}</Table.Th><Table.Th>{t("Kişi")}</Table.Th><Table.Th>{t("İşlem")}</Table.Th><Table.Th>{t("Ayrıntı")}</Table.Th></Table.Tr></Table.Thead>
          <Table.Tbody>
            {(q.data?.items ?? []).map((a) => (
              <Table.Tr key={a.id}>
                <Table.Td style={{ whiteSpace: "nowrap" }}>{dateTime(a.at)}</Table.Td>
                <Table.Td>{a.actor}</Table.Td>
                <Table.Td><Badge variant="light" color={a.action === "login_failed" ? "red" : "gray"}>{ACTION_LABELS[a.action] ? t(ACTION_LABELS[a.action]) : a.action}</Badge></Table.Td>
                <Table.Td><Text size="xs" className="mono cell-ellipsis">{JSON.stringify(a.detail)}</Text></Table.Td>
              </Table.Tr>
            ))}
          </Table.Tbody>
        </Table>
      </ScrollArea.Autosize>
      {q.data && <Pager paging={paging} total={q.data.total} />}
    </Paper>
  );
}
