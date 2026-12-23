# El bot en Linux

Guia para levantar el MarketplaceBot en un servidor Debian sin pantalla.
Es el tercer sistema soportado, junto a Windows (tarea programada) y la Mac
(launchd). Todo lo que depende del sistema operativo vive en
`marketplace_platform.py`; el bot en si no necesito cambios para correr aqui.

## Lo que hace falta

- Debian 13 (trixie) o similar, instalado sin escritorio.
  Si por error se instalo uno: `sudo systemctl set-default multi-user.target`.
- Paquetes: `xvfb x11vnc xdotool imagemagick git python3-venv zram-tools`
- Google Chrome estable (el paquete `.deb` oficial).
- Un usuario normal, no root. Aqui se llama `raul`.

Con 4 GB de RAM va sobrado: en reposo el sistema entero usa unos 530 MB.

## La pantalla virtual

Facebook necesita un Chrome de verdad, con ventana. En un servidor sin monitor
eso lo da **Xvfb**: una pantalla X que existe solo en memoria. El bot se conecta
a Chrome por `debugger_address` (modo attach de Selenium), igual que en Windows.

- `servicios_linux/xvfb.service` levanta la pantalla `:99` a 1920x1080.
- `servicios_linux/x11vnc.service` permite **mirar** esa pantalla por VNC.
  Escucha solo en `127.0.0.1`, asi que la unica via es un tunel SSH:

      ssh -N -L 5900:127.0.0.1:5900 usuario@servidor

  y luego conectar un visor VNC a `127.0.0.1:5900`.

Solo hace falta mirarla cuando Facebook pide una verificacion o un QR.

## Los servicios

| Fichero | Que corre |
|---|---|
| `xvfb.service` | la pantalla virtual `:99` |
| `x11vnc.service` | acceso a esa pantalla, solo local |
| `marketplacebot.service` | el trabajador programado |
| `marketplacepanel.service` | el panel web, solo local |

Instalarlos:

    sudo cp servicios_linux/*.service /etc/systemd/system/
    sudo systemctl daemon-reload
    sudo systemctl enable --now xvfb x11vnc marketplacebot marketplacepanel

Los ficheros suponen que el bot esta en `/home/raul/bot` y que el usuario es
`raul`. Si cambias de ruta o de usuario, ajusta `WorkingDirectory`, `User` y
`ExecStart` en los cuatro.

El trabajador se lanza con `ejecutar_trabajador_linux.sh`, que es el equivalente
de `ejecutar_trabajador_marketplace.sh` en la Mac: entra en el directorio, fija
`DISPLAY` y ejecuta `marketplace_scheduler_worker.py` desde el entorno virtual.

## Las claves

Van en `~/.config/marketplacebot/env`, con permisos `600`, una por linea:

    OPENAI_API_KEY=...
    SGI_MONITOR_KEY=...
    SGI_INTEGRATION_KEY=...

systemd lo lee por `EnvironmentFile`. El codigo mira primero la variable de
entorno y solo despues el almacen cifrado del sistema, asi que en Linux basta
con este fichero (no hay DPAPI ni Llavero).

La llave de integracion la emite el SGI en **Integraciones > Nueva llave**, con
uso **lectura del catalogo**. Caduca a los 90 dias; cuando vence, el bot
responde `ACCESS_DENIED` y hay que emitir otra. La de sincronizacion es
distinta y usa el identificador de instalacion de
`marketplace_integrations.json` (`sgi.monitor.instance_key`).

## El panel

Es un servidor HTTP propio, no una ventana. Escucha en `127.0.0.1:8787` y pide
un token que se regenera en cada arranque, en
`marketplace_dashboard_token.txt`. Para abrirlo desde otro equipo:

    ssh -N -L 8787:127.0.0.1:8787 usuario@servidor

y luego `http://127.0.0.1:8787/?token=<el token>`.

No uses la bandera `--allow-remote` salvo que sepas lo que haces: expone el
panel a la red.

## Tres cosas que cuestan tiempo si no se saben

**La sesion de Facebook no sobrevive sola.** Al entrar por QR, Chrome crea las
cookies `c_user` y `xs` como cookies *de sesion*: las guarda en memoria y las
tira al cerrar. Y el bot cierra Chrome cuando esta ocioso para liberar memoria,
asi que se pierden en la primera hora. La solucion es poner
`session.restore_on_startup = 1` en el `Preferences` del perfil, **con Chrome
cerrado**, y hacerlo *antes* de iniciar sesion.

**El inicio por QR tiene dos pasos.** Escanear el codigo no basta: despues el
telefono pide confirmar un numero de dos cifras que solo aparece en la pantalla
del servidor. Hay que mirarla por VNC para leerlo.

**Reiniciar el servicio no fuerza una sincronizacion.** El trabajador decide
cuando toca por `attempted_at_epoch`, el ultimo *intento*, no el ultimo exito.
Tras un fallo espera 10 minutos (`SGI_RETRY_AFTER_FAILURE_SECONDS`); tras un
exito, una hora. Si cambias una clave y no ves reaccion, dale diez minutos.

## Ajustes del servidor

Para que la laptop no se duerma al cerrar la tapa, en
`/etc/systemd/logind.conf.d/99-servidor.conf`:

    [Login]
    HandleLidSwitch=ignore
    HandleLidSwitchExternalPower=ignore
    HandleLidSwitchDocked=ignore
    IdleAction=ignore

Y para que el wifi no se apague solo:

    nmcli connection modify <conexion> 802-11-wireless-powersave disable
