import { useRef, useState } from "react";
import { helpnetRequest } from "../api/helpnet";
import { HelpnetPackageControls } from "./HelpnetPackageControls";
import { HelpnetInitialRecovery } from "./HelpnetInitialRecovery";
import type { HelpnetDevice } from "./HelpnetWorkspace";

type AccessAction = "registration" | "keys";

type DeviceAccessProps = { device: HelpnetDevice; onChanged: () => Promise<void> };

export function HelpnetDeviceAccess(props: DeviceAccessProps) {
  return <BoundDeviceAccess key={props.device.id} {...props}/>;
}

function BoundDeviceAccess({ device, onChanged }: DeviceAccessProps) {
  const [confirmation, setConfirmation] = useState<AccessAction | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const pending = useRef(false);
  const target = device.hostname || device.display_name || device.label;
  async function revoke(action: AccessAction) {
    if (pending.current) return;
    pending.current = true; setBusy(true); setError(""); setNotice("");
    try {
      const result = await helpnetRequest<{ ok?: boolean; vpn_revoked?: boolean }>(`/api/helpnet/devices/${device.id}${action === "keys" ? "/helpnet" : ""}`,
        { method: "DELETE", timeoutMs: 240_000 });
      if (action === "keys" ? result?.vpn_revoked !== true : result?.ok !== true)
        throw new Error("Сервер не подтвердил отзыв. Обновите состояние перед следующим действием.");
      setNotice(action === "keys" ? "Регистрация и ключ VPN отозваны на сервере. Локальное удаление проверяется отдельно."
        : "Регистрация отозвана. VPN сохранён; восстановление регистрации доступно в «Компоненты»." );
      setConfirmation(null); await onChanged();
    } catch (cause) {
      setError("Результат отзыва требует проверки. " + (cause instanceof Error ? cause.message : String(cause)));
      await onChanged().catch(() => undefined);
    } finally { pending.current = false; setBusy(false); }
  }
  return <div className="helpnet-device-access">
    <section className="helpnet-maintenance-plan" aria-label="Регистрация и ключи выбранного ПК">
      <strong>Доступ к {target}</strong>
      <p>Регистрация: {device.registration_active ? "активна" : device.registration_state === "revoked" ? "отозвана" : "ожидается"}.
        {device.vpn_removal && ` Отзыв VPN: ${{ confirmed: "подтверждён", queued: "в очереди", running: "выполняется", unconfirmed: "требует проверки" }[device.vpn_removal] ?? device.vpn_removal}.`}</p>
      <p className="helpnet-maintenance-muted">Отзыв регистрации закрывает агентный доступ. Полный отзыв дополнительно закрывает VPN-ключ на сервере. Чтобы удалить Helpnet с самого ПК, откройте на нём «Пуск» → Helpnet → «Удалить подключение Helpnet».</p>
      {!device.registration_active && device.registration_state === "issued" && !device.vpn_removal && <p role="status">ПК ещё не зарегистрирован. Чтобы подключить его, выпустите ниже полный пакет и запустите его на этом ПК. Если подключение больше не нужно, полный отзыв отменяет его целиком; под тем же названием ПК потом можно подключить заново.</p>}
      <div className="helpnet-maintenance-actions">
        <button disabled={busy || !device.registration_active} onClick={() => setConfirmation("registration")}>Отозвать регистрацию</button>
        <button disabled={busy || device.vpn_removal === "confirmed"} onClick={() => setConfirmation("keys")}>{device.vpn_removal ? "Повторить отзыв ключа VPN" : "Отозвать регистрацию и ключ VPN"}</button>
      </div>
      {confirmation && <div role="alertdialog" aria-label="Подтверждение отзыва доступа">
        <p>{confirmation === "keys" ? `Полностью отключить ${target} от Helpnet? Текущий VPN-ключ будет отозван; повторное подключение потребует новой выдачи.`
          : `Отозвать регистрацию ${target}? Агент и наблюдение остановятся; VPN останется доступным для восстановления.`}</p>
        <button disabled={busy} onClick={() => void revoke(confirmation)}>Подтвердить отзыв</button>
        <button disabled={busy} onClick={() => setConfirmation(null)}>Отмена</button>
      </div>}
      {busy && <p role="status">Ожидаем подтверждение сервера…</p>}
      {notice && <p role="status">{notice}</p>}
      {error && <p role="alert">{error}</p>}
    </section>
    <HelpnetInitialRecovery device={device.id} hostname={device.hostname || ""} job={device.maintenance.job} onChanged={() => { void onChanged(); }}/>
    <HelpnetPackageControls key={device.id} device={device} onChanged={onChanged}/>
  </div>;
}
