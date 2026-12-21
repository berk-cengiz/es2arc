import {
  AppShell, Badge, Box, Burger, Group, Indicator, Menu, NavLink, Text, Tooltip, UnstyledButton,
  useMantineColorScheme,
} from "@mantine/core";
import { useDisclosure, useLocalStorage } from "@mantine/hooks";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  IconArchive, IconCalendarStats, IconChevronDown, IconLayoutSidebarLeftCollapse, IconLayoutSidebarLeftExpand,
  IconLanguage, IconListCheck, IconLogout, IconMoon,
  IconDatabaseCog, IconLayoutDashboard, IconSearch, IconServer, IconShieldCheck, IconSun, IconUsers,
} from "@tabler/icons-react";
import { Navigate, Route, Routes, useLocation, useNavigate } from "react-router-dom";
import dayjs from "dayjs";
import { api, type Meta, type OverviewData } from "./api";
import { resetCache, useIsAdmin, useMe } from "./auth";
import { useAlerts } from "./components";
import { t, useI18n } from "./i18n";
import { MaintenancePage } from "./pages/Maintenance";
import { OverviewPage } from "./pages/Overview";
import { IntegrityReportPage } from "./pages/Report";
import { SearchPage } from "./pages/Search";
import { StatusPage } from "./pages/Status";
import { TasksPage } from "./pages/Tasks";
import { AuditPage } from "./pages/Audit";
import { TenantsPage } from "./pages/Tenants";
import { WizardPage } from "./pages/Wizard";
import { UsersPage } from "./pages/Users";

const NAV = [
  { to: "/overview", label: "Genel bakış", icon: IconLayoutDashboard, group: "İzleme" },
  { to: "/search", label: "Arama", icon: IconSearch },
  { to: "/status", label: "Arşiv durumu", icon: IconCalendarStats },
  { to: "/tasks", label: "İşler", icon: IconListCheck },
  { to: "/audit", label: "Denetim kayıtları", icon: IconShieldCheck, admin: true, group: "Yönetim" },
  { to: "/tenants", label: "Projeler ve kaynaklar", icon: IconServer, admin: true },
  { to: "/maintenance", label: "ES bakımı", icon: IconDatabaseCog, admin: true },
  { to: "/users", label: "Kullanıcılar", icon: IconUsers, admin: true },
];

export function App() {
  const me = useMe();
  const isAdmin = useIsAdmin();
  const [opened, { toggle, close }] = useDisclosure();
  const location = useLocation();
  const navigate = useNavigate();
  const qc = useQueryClient();
  const { colorScheme, setColorScheme } = useMantineColorScheme();
  const { lang, setLang } = useI18n();
  // Masaüstünde sol menü daraltılabilir (yalnız simgeler); tercih tarayıcıda saklanır.
  const [compact, setCompact] = useLocalStorage({ key: "es2arc-nav-compact", defaultValue: false }); // gitleaks:allow (tarayıcı ayar adı)
  const alerts = useAlerts();
  const risky = alerts.data?.length ?? 0;
  const meta = useQuery({ queryKey: ["meta"], queryFn: () => api.get<Meta>("/api/meta"), staleTime: Infinity });

  async function logout() {
    await api.post("/api/auth/logout").catch(() => undefined);
    resetCache(qc);
    qc.setQueryData(["me"], null);
  }

  return (
    <AppShell header={{ height: 52 }} padding="md"
      navbar={{ width: compact ? 64 : 230, breakpoint: "sm", collapsed: { mobile: !opened } }}>
      <AppShell.Header>
        <Group h="100%" px="md" justify="space-between">
          <Group gap="xs">
            <Burger opened={opened} onClick={toggle} hiddenFrom="sm" size="sm" aria-label={t("Menü")} />
            <div className="brand-mark"><IconArchive size={16} stroke={2} /></div>
            <Text fw={700}>es2arc</Text>
            <Text c="dimmed" size="sm" visibleFrom="xs">{t("Log arşivi")}</Text>
          </Group>
          <Group gap="md" wrap="nowrap">
          <SystemPill onClick={() => navigate("/overview")} />
          <Menu position="bottom-end" withinPortal>
            <Menu.Target>
              <UnstyledButton aria-label={t("Kullanıcı menüsü")}>
                <Group gap={4} wrap="nowrap">
                  <Text size="sm" fw={500}>{me.username}</Text>
                  <Text size="xs" c="dimmed" visibleFrom="sm">({me.role === "admin" ? t("yönetici") : t("izleyici")})</Text>
                  <IconChevronDown size={14} />
                </Group>
              </UnstyledButton>
            </Menu.Target>
            <Menu.Dropdown>
              <Menu.Item leftSection={colorScheme === "dark" ? <IconSun size={16} /> : <IconMoon size={16} />}
                onClick={() => setColorScheme(colorScheme === "dark" ? "light" : "dark")}>
                {colorScheme === "dark" ? t("Açık tema") : t("Koyu tema")}
              </Menu.Item>
              <Menu.Divider />
              <Menu.Label>{t("Dil")}</Menu.Label>
              <Menu.Item leftSection={<IconLanguage size={16} />} disabled={lang === "tr"} onClick={() => setLang("tr")}>Türkçe</Menu.Item>
              <Menu.Item leftSection={<IconLanguage size={16} />} disabled={lang === "en"} onClick={() => setLang("en")}>English</Menu.Item>
              <Menu.Divider />
              <Menu.Item leftSection={<IconLogout size={16} />} onClick={logout}>{t("Çıkış")}</Menu.Item>
            </Menu.Dropdown>
          </Menu>
          </Group>
        </Group>
      </AppShell.Header>

      <AppShell.Navbar p="xs">
        <AppShell.Section grow>
          {NAV.filter((n) => !n.admin || isAdmin).map((n) => {
            const badge = n.to === "/status" && risky ? risky : 0;
            const narrow = compact && !opened;  // mobilde açılan menü her zaman geniş
            const heading = n.group && (narrow ? n.group !== "İzleme" && <Box key={`g-${n.group}`} my={8} mx="sm" h={1} bg="var(--mantine-color-default-border)" />
              : <div key={`g-${n.group}`} className="kicker nav-group">{t(n.group)}</div>);
            const icon = narrow && badge
              ? <Indicator color="red" size={8} offset={2}><n.icon size={20} stroke={1.6} /></Indicator>
              : <n.icon size={narrow ? 20 : 18} stroke={1.6} />;
            return (
              [heading, <Tooltip key={n.to} label={t(n.label)} position="right" disabled={!narrow} withArrow>
                <NavLink className="nav-link" label={narrow ? undefined : t(n.label)} leftSection={icon} aria-label={t(n.label)}
                  rightSection={!narrow && badge ? <Badge size="xs" color="red">{badge}</Badge> : undefined}
                  active={location.pathname.startsWith(n.to)}
                  styles={narrow ? { root: { justifyContent: "center" }, section: { marginInlineEnd: 0 } } : undefined}
                  onClick={() => { navigate(n.to); close(); }} />
              </Tooltip>]
            );
          })}
          <Box visibleFrom="sm" mt="xs">
            <Tooltip label={t("Menüyü genişlet")} position="right" disabled={!compact} withArrow>
              <NavLink label={compact ? undefined : t("Menüyü daralt")} c="dimmed"
                aria-label={compact ? t("Menüyü genişlet") : t("Menüyü daralt")}
                leftSection={compact ? <IconLayoutSidebarLeftExpand size={20} stroke={1.6} />
                  : <IconLayoutSidebarLeftCollapse size={18} stroke={1.6} />}
                styles={compact ? { root: { justifyContent: "center" }, section: { marginInlineEnd: 0 } } : undefined}
                onClick={() => setCompact((c) => !c)} />
            </Tooltip>
          </Box>
        </AppShell.Section>
        {!(compact && !opened) && (
          <AppShell.Section>
            <Text size="xs" c="dimmed" px="sm">
              v{meta.data?.version} · {t("günler UTC · saatler {tz}", { tz: Intl.DateTimeFormat().resolvedOptions().timeZone })}
            </Text>
          </AppShell.Section>
        )}
      </AppShell.Navbar>

      <AppShell.Main>
        <Routes>
          <Route path="/overview" element={<OverviewPage />} />
          <Route path="/search" element={<SearchPage />} />
          <Route path="/status" element={<StatusPage />} />
          <Route path="/reports/integrity" element={<IntegrityReportPage />} />
          <Route path="/tasks" element={<TasksPage />} />
          {isAdmin && <Route path="/audit" element={<AuditPage />} />}
          {isAdmin && <Route path="/tenants" element={<TenantsPage />} />}
          {isAdmin && <Route path="/tenants/wizard" element={<WizardPage />} />}
          {isAdmin && <Route path="/users" element={<UsersPage />} />}
          {isAdmin && <Route path="/maintenance" element={<MaintenancePage />} />}
          <Route path="*" element={<Navigate to="/overview" replace />} />
        </Routes>
      </AppShell.Main>
    </AppShell>
  );
}

/** Üst bardaki sistem durumu: uyarı sayısı, canlı worker sayısı ve sıradaki otomatik arşivleme penceresi. */
function SystemPill({ onClick }: { onClick: () => void }) {
  const q = useQuery({ queryKey: ["overview"], queryFn: () => api.get<OverviewData>("/api/overview"), refetchInterval: 60_000 });
  const o = q.data;
  if (!o) return null;
  const issues = o.attention.length;
  const alive = o.workers.filter((w) => w.alive).length;
  const next = o.freshness.map((f) => f.next_window).filter((x): x is string => !!x).sort()[0];
  const paused = o.attention.some((a) => a.kind === "global_pause");
  const color = issues ? (paused ? "#fab219" : "#ec835a") : "#0ca30c";
  return (
    <UnstyledButton className="sys-pill" onClick={onClick} visibleFrom="md">
      <span className="sys-dot" style={{ background: color, boxShadow: `0 0 0 3px color-mix(in srgb, ${color} 22%, transparent)` }} />
      {issues ? t("{n} uyarı", { n: issues }) : t("Sistem normal")}
      <span>· {t("{n} worker", { n: alive })}</span>
      {next && <span>· {t("sıradaki pencere")} <span className="num">{dayjs(next).format("HH:mm")}</span></span>}
    </UnstyledButton>
  );
}
