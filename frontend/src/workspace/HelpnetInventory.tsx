import { useCallback, useState, type ReactNode } from "react";
import { RefreshCw } from "lucide-react";
import { helpnetRequest } from "../api/helpnet";
import type { InventorySection, InventorySoftware, InventoryUpdate } from "../api/helpnetInventory";
import type { MaintenanceState } from "./HelpnetMaintenance";
import { useHelpnetRefresh } from "./useHelpnetRefresh";
import "./HelpnetInventory.css";

const missing = "Нет данных";
const date = (value: number | null | undefined) => value != null && Number.isFinite(value) && value >= 0 ? new Date(value * 1000).toLocaleString() : missing;
const text = (value: string | null | undefined) => value?.trim() || missing;
const number = (value: number | null | undefined, unit = "") => value != null && Number.isFinite(value) && value >= 0 ? `${value.toLocaleString()}${unit}` : missing;
const yes = (value: boolean | null | undefined) => value == null ? missing : value ? "Да" : "Нет";
const bytes = (value: number | null | undefined) => value != null && Number.isFinite(value) && value >= 0
  ? `${(value / 1024 ** 3).toLocaleString(undefined, { maximumFractionDigits: 2 })} ГиБ` : missing;
const count = (section: InventorySection<unknown>) => section.total_count == null ? "Количество неизвестно"
  : section.truncated ? `Показано ${section.rows.length} из ${section.total_count.toLocaleString()}` : `${section.total_count.toLocaleString()} объектов`;
const errors = { provider_missing: "Источник Windows недоступен", access_denied: "Windows отказала в доступе", query_failed: "Запрос Windows не выполнен", timeout: "Истекло время запроса Windows", size_limit: "Достигнут предел размера снимка" };
const measured = (section: InventorySection<unknown>) => <small className="helpnet-inventory-note">{section.status === "unavailable" ? "Проверено" : "Измерено"}: {date(section.collected_at)}{section.status === "partial" ? " · частичные данные" : section.status === "unavailable" ? " · недоступно" : ""}{Date.now() / 1000 - section.collected_at > 86_400 ? " · старше суток" : ""}</small>;

function Facts({ values }: { values: [string, ReactNode][] }) {
  return <dl className="helpnet-inventory-facts">{values.map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}</dl>;
}

function Row({ title, children }: { title: string; children: ReactNode }) {
  return <article className="helpnet-inventory-row"><h4>{title}</h4>{children}</article>;
}

function Section<T>({ title, section, children, note }: { title: string; section: InventorySection<T>; children: ReactNode; note?: string }) {
  const stale = Date.now() / 1000 - section.collected_at > 86_400;
  return <details className="helpnet-inventory-section">
    <summary><strong>{title}</strong><span>{section.status === "unavailable" ? "Недоступно" : section.status === "partial" ? "Частичные данные" : count(section)}</span></summary>
    <div className="helpnet-inventory-section-body"><header>
      <p className="helpnet-inventory-note">{section.status === "unavailable" ? "Проверено" : "Измерено"} на ПК: {date(section.collected_at)}{stale ? " · данные старше суток" : ""}</p>
      {section.error_code && <p className="helpnet-inventory-note">{errors[section.error_code]}</p>}
      {section.status === "partial" && <p className="helpnet-inventory-note">Раздел получен не полностью. {count(section)}.</p>}
      {section.truncated && <p className="helpnet-inventory-note">Список сокращён модулем: в снимок вошли {section.rows.length} из {section.total_count ?? "неизвестного количества"} объектов.</p>}
      {note && <p className="helpnet-inventory-note">{note}</p>}
    </header>{section.status === "unavailable" ? <p>Сведения не получены. Отсутствие объекта не подтверждено.</p>
      : section.rows.length === 0 ? <p>{section.total_count === 0 ? "Объектов не обнаружено при этом замере." : "В снимке нет строк этого раздела."}</p> : children}</div>
  </details>;
}

function PagedTable<T>({ rows, label, searchText, columns, cells }: {
  rows: T[]; label: string; searchText: (row: T) => string; columns: string[]; cells: (row: T) => ReactNode[];
}) {
  const [query, setQuery] = useState("");
  const [page, setPage] = useState(0);
  const needle = query.trim().toLocaleLowerCase();
  const filtered = rows.filter(row => !needle || searchText(row).toLocaleLowerCase().includes(needle));
  const pages = Math.max(1, Math.ceil(filtered.length / 25));
  const current = Math.min(page, pages - 1);
  return <>
    <label className="helpnet-inventory-filter">Поиск в сохранённом списке: {label}<input type="search" value={query} onChange={event => { setQuery(event.target.value); setPage(0); }} placeholder="Название, версия или издатель"/></label>
    <p role="status" className="helpnet-inventory-note">Найдено {filtered.length} из {rows.length} строк снимка. Поиск выполняется на этом компьютере оператора.</p>
    <div className="helpnet-inventory-table-region" tabIndex={0} role="region" aria-label={label}><table><caption>{label}</caption>
      <thead><tr>{columns.map(column => <th key={column} scope="col">{column}</th>)}</tr></thead>
      <tbody>{filtered.slice(current * 25, (current + 1) * 25).map((row, index) => <tr key={current * 25 + index}>{cells(row).map((value, column) => <td key={column}>{value}</td>)}</tr>)}</tbody>
    </table></div>
    {filtered.length === 0 && <p>Совпадений в сохранённом списке нет.</p>}
    {pages > 1 && <nav className="helpnet-inventory-pages" aria-label={`Страницы: ${label}`}>
      <button type="button" disabled={current === 0} onClick={() => setPage(current - 1)}>Назад</button><span>Страница {current + 1} из {pages}</span>
      <button type="button" disabled={current + 1 >= pages} onClick={() => setPage(current + 1)}>Далее</button></nav>}
  </>;
}

const softwareSearch = (row: InventorySoftware) => [row.name, row.version, row.publisher, row.architecture].filter(Boolean).join(" ");
const updateSearch = (row: InventoryUpdate) => [row.hotfix_id, row.description].filter(Boolean).join(" ");
const architecture = (value: InventorySoftware["architecture"]) => value == null || value === "unknown" ? "Архитектура не определена" : value;

export function HelpnetInventory({ deviceId, onMaintenance }: { deviceId: string; onMaintenance: () => void }) {
  const load = useCallback(async (signal: AbortSignal) => ({ deviceId, state: await helpnetRequest<MaintenanceState>(`/api/helpnet/devices/${encodeURIComponent(deviceId)}/maintenance`, { signal }) }), [deviceId]);
  const { data: snapshot, refreshing, error, refresh } = useHelpnetRefresh(load, 600_000);
  const data = snapshot?.deviceId === deviceId ? snapshot.state : null;
  const computer = data?.computer?.version === 1 ? data.computer : null;
  const s = computer?.sections;
  const os = s?.os.rows[0];
  const memory = s?.memory.rows[0];
  const volumeIds = new Set<string>();
  const volumes = s?.volumes.rows.filter(row => {
    const identity = row.name || row.mount;
    if (!identity || volumeIds.has(identity.toLocaleLowerCase())) return false;
    const valid = row.used_bytes != null && Number.isFinite(row.used_bytes) && row.used_bytes >= 0
    && row.free_bytes != null && Number.isFinite(row.free_bytes) && row.free_bytes >= 0
    && (row.capacity_bytes == null || row.used_bytes + row.free_bytes <= row.capacity_bytes);
    if (valid) volumeIds.add(identity.toLocaleLowerCase());
    return valid;
  });
  const volumeUsed = volumes?.reduce((sum, row) => sum + row.used_bytes!, 0);
  const volumeFree = volumes?.reduce((sum, row) => sum + row.free_bytes!, 0);
  const age = computer ? Date.now() / 1000 - computer.collected_at : 0;
  return <section className="helpnet-inventory" aria-label="Инвентаризация этого ПК">
    <header className="helpnet-inventory-heading"><div><h3>Компьютер и Windows</h3><p className="helpnet-inventory-note">Сохранённые замеры модуля обслуживания. Чтение сервера — раз в 10 минут.</p></div>
      <button className="helpnet-refresh-button" disabled={refreshing} aria-busy={refreshing} aria-label="Обновить сохранённый инвентарь" onClick={() => void refresh()}><RefreshCw size={14}/>{refreshing ? "Получаем…" : "Обновить"}</button></header>
    {error && <p role="alert" className="helpnet-inventory-warning">Не удалось прочитать инвентарь. {error}{computer ? " Показан предыдущий ответ сервера." : ""}</p>}
    {!data && refreshing && <p role="status">Загружаем сохранённый инвентарь…</p>}
    {data && !computer && <><p>Подробный инвентарь ещё не получен. Установите или обновите модуль обслуживания и дождитесь его сообщения. Прежняя версия модуля могла передавать только компоненты Helpnet.</p>
      <button className="helpnet-refresh-button" onClick={onMaintenance}>Открыть компоненты и обновление модуля</button></>}
    {computer && s && <>
      <p className="helpnet-inventory-note">Замер завершён на ПК: {date(computer.collected_at)}<br/>Получен сервером: {date(data?.computer_received_at)}<br/>Последний контакт модуля: {date(data?.last_seen)}</p>
      {age > 86_400 && <p className="helpnet-inventory-warning">Инвентарь старше суток. Новый контакт модуля не означает, что этот снимок обновлён.</p>}
      {age < -300 && <p className="helpnet-inventory-warning">Время замера опережает часы оператора. Проверьте часы ПК; свежесть снимка не подтверждена.</p>}
      <dl className="helpnet-inventory-overview"><div><dt>Windows</dt><dd>{text(os?.caption)}{os?.build != null && ` · сборка ${os.build}${os.ubr != null ? `.${os.ubr}` : ""}`}{measured(s.os)}</dd></div>
        <div><dt>Процессор</dt><dd>{text(s.cpu.rows[0]?.name)}{measured(s.cpu)}</dd></div>
        <div><dt>Материнская плата</dt><dd>{text(s.baseboard.rows[0]?.product)}{measured(s.baseboard)}</dd></div>
        <div><dt>Оперативная память</dt><dd>Установлено: {bytes(memory?.installed_bytes)}<br/>Занято: {bytes(memory?.used_bytes)}<br/>Доступно Windows: {bytes(memory?.available_bytes)}{measured(s.memory)}</dd></div>
        <div><dt>Физические диски</dt><dd><span>{s.physical_disks.total_count == null ? missing : number(s.physical_disks.total_count)}{s.physical_disks.status === "partial" && " · частичный замер"}</span>{measured(s.physical_disks)}</dd></div>
        <div><dt>Место на томах</dt><dd>{volumes?.length ? <>Занято: {bytes(volumeUsed)}<br/>Свободно: {bytes(volumeFree)}</> : missing}
          <small className="helpnet-inventory-note">{volumes?.length ?? 0} томов с обоими значениями из {s.volumes.rows.length} строк снимка{s.volumes.status === "partial" || s.volumes.truncated || volumes?.length !== s.volumes.rows.length ? " · частичные данные" : ""}{s.volumes.truncated && ` (всего ${s.volumes.total_count ?? "неизвестно"})`}</small>{measured(s.volumes)}</dd></div></dl>
      <Section title="Windows и загрузка" section={s.os}><div className="helpnet-inventory-rows">{s.os.rows.map((row, i) => <Row key={i} title={text(row.caption)}><Facts values={[
        ["Редакция", text(row.edition)], ["Версия", text(row.version)], ["Выпуск", text(row.display_version)], ["Сборка", row.build == null ? missing : `${row.build}${row.ubr != null ? `.${row.ubr}` : ""}`], ["Архитектура", text(row.architecture)],
        ["Установлена", date(row.installed_at)], ["Последняя загрузка", date(row.boot_at)], ["Работа после загрузки", row.uptime_seconds == null ? missing : `${Math.floor(row.uptime_seconds / 86400)} д ${Math.floor(row.uptime_seconds % 86400 / 3600)} ч ${Math.floor(row.uptime_seconds % 3600 / 60)} мин`],
      ]}/></Row>)}</div></Section>
      <Section title="Система и идентификация" section={s.system}><div className="helpnet-inventory-rows">{s.system.rows.map((row, i) => <Row key={i} title={text(row.hostname)}><Facts values={[["Производитель", text(row.manufacturer)], ["Модель", text(row.model)], ["Серийный номер", text(row.serial)], ["Домен / рабочая группа", text(row.domain)], ["В домене", yes(row.domain_joined)]]}/></Row>)}</div></Section>
      <Section title="Процессоры" section={s.cpu}><div className="helpnet-inventory-rows">{s.cpu.rows.map((row, i) => <Row key={i} title={text(row.name)}><Facts values={[["Производитель", text(row.manufacturer)], ["Сокет", text(row.socket)], ["Ядра", number(row.cores)], ["Потоки", number(row.threads)], ["Максимальная частота", number(row.max_clock_mhz, " МГц")], ["Частота при замере", number(row.current_clock_mhz, " МГц")]]}/></Row>)}</div></Section>
      <Section title="Оперативная память" section={s.memory} note="Установленная память и доступная Windows память могут различаться. Занято / доступно относятся к видимой Windows памяти при замере."><div className="helpnet-inventory-rows">{s.memory.rows.map((row, i) => <Row key={i} title="Объём ОЗУ"><Facts values={[["Установлено физически", bytes(row.installed_bytes)], ["Видно Windows", bytes(row.total_visible_bytes)], ["Занято Windows", bytes(row.used_bytes)], ["Доступно Windows", bytes(row.available_bytes)]]}/></Row>)}</div></Section>
      <Section title="Модули памяти" section={s.memory_modules}><div className="helpnet-inventory-rows">{s.memory_modules.rows.map((row, i) => <Row key={i} title={row.slot || `Модуль ${i + 1}`}><Facts values={[["Объём", bytes(row.capacity_bytes)], ["Тип", text(row.type)], ["Производитель", text(row.manufacturer)], ["Артикул", text(row.part_number)], ["Серийный номер", text(row.serial)], ["Номинальная частота", number(row.speed_mhz, " МГц")], ["Настроенная частота", number(row.configured_speed_mhz, " МГц")]]}/></Row>)}</div></Section>
      <Section title="Материнская плата" section={s.baseboard}><div className="helpnet-inventory-rows">{s.baseboard.rows.map((row, i) => <Row key={i} title={text(row.product)}><Facts values={[["Производитель", text(row.manufacturer)], ["Версия", text(row.version)], ["Серийный номер", text(row.serial)]]}/></Row>)}</div></Section>
      <Section title="BIOS" section={s.bios}><div className="helpnet-inventory-rows">{s.bios.rows.map((row, i) => <Row key={i} title={text(row.manufacturer)}><Facts values={[["Версия", text(row.version)], ["Серийный номер", text(row.serial)], ["Дата выпуска", date(row.released_at)]]}/></Row>)}</div></Section>
      <Section title="Видеокарты" section={s.gpu} note="Видеопамять сообщена Win32_VideoController.AdapterRAM (32-битное поле). Значение может быть занижено для карт с памятью больше 4 ГиБ; объём не подтверждён отдельно."><div className="helpnet-inventory-rows">{s.gpu.rows.map((row, i) => <Row key={i} title={text(row.name)}><Facts values={[["Видеопроцессор", text(row.processor)], ["Драйвер", text(row.driver_version)], ["Видеопамять по данным Windows", bytes(row.memory_bytes)], ["Состояние Windows", text(row.status)]]}/></Row>)}</div></Section>
      <Section title="Физические диски" section={s.physical_disks} note="Количество устройств хранения по данным Windows. Разделы и логические тома приведены отдельно."><div className="helpnet-inventory-rows">{s.physical_disks.rows.map((row, i) => <Row key={i} title={`${row.index == null ? `Диск ${i + 1}` : `Диск ${row.index}`} · ${text(row.model)}`}><Facts values={[["Ёмкость", bytes(row.size_bytes)], ["Носитель", text(row.media_type)], ["Шина", text(row.bus)], ["Серийный номер", text(row.serial)], ["Состояние Windows", text(row.status)]]}/></Row>)}</div></Section>
      <Section title="Тома и свободное место" section={s.volumes} note="Ёмкость, занятое и свободное место показаны для каждого тома. Это не число физических дисков."><div className="helpnet-inventory-rows">{s.volumes.rows.map((row, i) => <Row key={i} title={row.mount || row.name || `Том ${i + 1}`}><Facts values={[["Метка", text(row.label)], ["Имя тома", text(row.name)], ["Файловая система", text(row.filesystem)], ["Ёмкость", bytes(row.capacity_bytes)], ["Занято", bytes(row.used_bytes)], ["Свободно", bytes(row.free_bytes)], ["Состояние Windows", text(row.status)]]}/></Row>)}</div></Section>
      <Section title="Сетевые адаптеры" section={s.adapters}><div className="helpnet-inventory-rows">{s.adapters.rows.map((row, i) => <Row key={i} title={text(row.name)}><Facts values={[["Описание", text(row.description)], ["MAC", text(row.mac)], ["IP-адреса", row.addresses.length ? row.addresses.join(", ") : missing], ["Скорость соединения", row.link_speed_bps == null ? missing : `${(row.link_speed_bps / 1_000_000).toLocaleString(undefined, { maximumFractionDigits: 2 })} Мбит/с`], ["Состояние Windows", text(row.status)]]}/></Row>)}</div></Section>
      <Section title="Установленное ПО" section={s.software} note="Программы из машинных разделов реестра Windows (HKLM, 32/64-бит). Пользовательские приложения и записи SystemComponent не входят. Поиск ограничен строками снимка."><PagedTable rows={s.software.rows} label="Установленное ПО" searchText={softwareSearch} columns={["Программа", "Версия", "Издатель"]} cells={row => [<>{text(row.name)}<small>{architecture(row.architecture)} · дата установки: {text(row.install_date)}</small></>, text(row.version), text(row.publisher)]}/></Section>
      <Section title="Установленные обновления Windows" section={s.updates} note="Обновления, сообщённые Win32_QuickFixEngineering; это не полный журнал всех типов обновлений. Наличие последних доступных обновлений этим замером не проверяется."><PagedTable rows={s.updates.rows} label="Установленные обновления Windows" searchText={updateSearch} columns={["Обновление", "Описание", "Установлено"]} cells={row => [text(row.hotfix_id), text(row.description), date(row.installed_at)]}/></Section>
      <Section title="Антивирус" section={s.antivirus} note="Состояние поставщиков защиты по данным Windows при замере. Это не заключение о безопасности ПК."><div className="helpnet-inventory-rows">{s.antivirus.rows.map((row, i) => <Row key={i} title={text(row.name)}><Facts values={[["Включён", yes(row.enabled)], ["Базы актуальны по данным поставщика", yes(row.up_to_date)], ["Код состояния поставщика", number(row.provider_state)]]}/></Row>)}</div></Section>
      <Section title="Брандмауэр Windows" section={s.firewall}><div className="helpnet-inventory-rows">{s.firewall.rows.map((row, i) => <Row key={i} title={text(row.profile)}><Facts values={[["Включён", yes(row.enabled)], ["Входящие по умолчанию", text(row.default_inbound)], ["Исходящие по умолчанию", text(row.default_outbound)]]}/></Row>)}</div></Section>
      <Section title="Шифрование BitLocker" section={s.bitlocker}><div className="helpnet-inventory-rows">{s.bitlocker.rows.map((row, i) => <Row key={i} title={row.mount || `Том ${i + 1}`}><Facts values={[["Защита", text(row.protection_status)], ["Состояние тома", text(row.volume_status)], ["Зашифровано", number(row.encryption_percentage, "%")]]}/></Row>)}</div></Section>
    </>}
  </section>;
}
