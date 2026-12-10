#!/usr/bin/env python3
"""panel.py: panel web local para ver la bandeja y las corridas de ORDENAR.

Etapa 5 (público): entrar con la clave, GET /, GET /descargar, POST /subir, POST /mover
y, con --publico NOMBRE, la vista pública (ver y descargar) y GET/POST /entrar.

Uso:
    python3 ~/panel/panel.py [--puerto N] [--bandeja CARPETA] [--registros CARPETA]
                             [--corridas CARPETA] [--reserva BYTES] [--publico NOMBRE]

Solo biblioteca estándar (Python 3.12).
"""

import argparse
import ctypes
import email.errors
import email.parser
import email.policy
import errno
import html
import http.server
import io
import json
import os
import pwd
import re
import secrets
import socketserver
import stat
import sys
import time
import urllib.parse

# La carpeta personal se toma de la base de usuarios, no de $HOME.
CASA = pwd.getpwuid(os.getuid()).pw_dir
PRACTICA = os.path.join(CASA, "practica")
NOMBRES_BANDEJAS = (
    "bandeja",
    "prueba_bandeja",
    "prueba_bandeja_caja_archivo",
    "prueba_bandeja_letras",
    "prueba_bandeja_bloqueada",
)
BANDEJA_NORMAL = os.path.join(PRACTICA, "bandeja")
CAJAS = ("imagenes", "documentos", "musica", "otros")

PUERTO_POR_DEFECTO = "8765"
REGISTROS_POR_DEFECTO = os.path.join(CASA, "registros_ordenar")
CORRIDAS_POR_DEFECTO = os.path.join(CASA, "pruebas_ordenar", "corridas")
RESERVA_FIJA = 20 * 1024 ** 3  # 20 GiB (S4)
MAXIMO_SUBIDA = 20 * 1024 * 1024  # 20 MiB, el pedido entero (S3)
MAXIMO_NOMBRE = 255  # bytes (S5, L1)
MAXIMO_ENTRAR = 1024  # bytes, el pedido POST /entrar entero (P7)

# P1: una parte de 1 a 63 caracteres (a-z, 0-9 y guiones, sin guion al principio ni al
# final), seguida de .trycloudflare.com.
NOMBRE_PUBLICO = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.trycloudflare\.com",
                            re.ASCII)
# P1 (b), etapa 5b: el túnel con nombre. Solo este nombre exacto; ningún otro del dominio.
NOMBRE_PUBLICO_FIJO = "panel.luca-practica-2026.top"

PLAZO_PEDIDO = 30  # segundos, total, desde que se conecta (A15)
PLAZO_RESPUESTA = 30  # segundos para entregar cada pedazo de la respuesta

CSP = ("default-src 'none'; style-src 'unsafe-inline'; "
       "form-action 'self'; frame-ancestors 'none'")

TEXTO_SIN_CORRIDAS = ("Todavía no hay corridas registradas. Se registran corriendo "
                      "python3 ~/panel/registrar.py <carpeta>")
TEXTO_SIN_PRUEBAS = "Todavía no hay pruebas guardadas"
TEXTO_FALTA_CLAVE = "Falta la clave: entrá con el enlace que muestra la consola del panel"
TEXTO_VISTA_PUBLICA = "Vista pública: solo ver y descargar."
TEXTO_ENTRAR_PUBLICO = "Entrar para subir y mover"

ABRIR_CARPETA = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
ABRIR_ARCHIVO = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


# ---------------------------------------------------------------------------
# Texto
# ---------------------------------------------------------------------------

def g4(valor):
    """Regla G4: un nombre (str o bytes) apto para mostrar en una sola línea.

    La barra invertida va doble; los caracteres de control como los escribe
    Python (\\n, \\t, \\r, \\xNN); cada byte que no es UTF-8 válido como \\xNN.
    """
    if isinstance(valor, bytes):
        valor = valor.decode("utf-8", "surrogateescape")
    partes = []
    for c in valor:
        o = ord(c)
        if c == "\\":
            partes.append("\\\\")
        elif c == "\n":
            partes.append("\\n")
        elif c == "\t":
            partes.append("\\t")
        elif c == "\r":
            partes.append("\\r")
        elif o < 32 or o == 127:
            partes.append("\\x%02x" % o)
        elif 0xDC80 <= o <= 0xDCFF:  # byte que no era UTF-8 válido
            partes.append("\\x%02x" % (o - 0xDC00))
        elif 0xD800 <= o <= 0xDFFF:  # otro sustituto suelto
            partes.append("\\u%04x" % o)
        else:
            partes.append(c)
    return "".join(partes)


def texto_largo(valor):
    """Para salidas y archivos de texto: se conservan los saltos de línea y los
    tabuladores; los demás caracteres de control se escriben como en G4."""
    partes = []
    for c in valor:
        o = ord(c)
        if c in "\n\t":
            partes.append(c)
        elif c == "\r":
            partes.append("\\r")
        elif o < 32 or o == 127:
            partes.append("\\x%02x" % o)
        elif 0xD800 <= o <= 0xDFFF:
            partes.append("\\u%04x" % o)
        else:
            partes.append(c)
    return "".join(partes)


def h(texto):
    """Todo texto que va a la página pasa por html.escape."""
    return html.escape(texto, quote=True)


def hn(nombre):
    """Nombre para la página: G4 y después html.escape."""
    return h(g4(nombre))


def motivo_error(e):
    """Motivo, en castellano, de una falla del sistema."""
    if isinstance(e, ErrorPanel):
        return str(e)
    numero = getattr(e, "errno", None)
    motivos = {
        errno.ENOENT: "no existe",
        errno.EACCES: "falta permiso",
        errno.EPERM: "falta permiso",
        errno.ELOOP: "es un enlace, y los enlaces no se siguen",
        errno.ENOTDIR: "no es una carpeta de verdad",
        errno.EISDIR: "es una carpeta",
        errno.ENAMETOOLONG: "el nombre es demasiado largo",
        errno.EIO: "error de entrada/salida del disco",
    }
    if numero in motivos:
        return motivos[numero]
    if isinstance(e, OSError) and e.strerror:
        return e.strerror
    return "%s: %s" % (type(e).__name__, e)


class ErrorPanel(Exception):
    pass


class Rechazo(Exception):
    """Un pedido que no se puede atender: se responde con este código y este mensaje."""

    def __init__(self, codigo, titulo, mensaje):
        super().__init__(mensaje)
        self.codigo = codigo
        self.titulo = titulo
        self.mensaje = mensaje


def codigo_para(e):
    """Código de 4.10 para una falla del sistema al buscar o abrir algo."""
    numero = getattr(e, "errno", None)
    if numero == errno.ENOENT:
        return 404, "No encontrado"
    if numero in (errno.EACCES, errno.EPERM, errno.ELOOP, errno.EISDIR, errno.ENOTDIR):
        return 409, "No se puede"
    if numero == errno.ENAMETOOLONG:
        return 400, "Pedido mal armado"
    return 500, "Falla del sistema"


# ---------------------------------------------------------------------------
# Disco (solo lectura, sin seguir enlaces)
# ---------------------------------------------------------------------------

def abrir_carpeta(ruta, dir_fd=None):
    """Abre una carpeta de verdad; si es un enlace, falla."""
    return os.open(ruta, ABRIR_CARPETA, dir_fd=dir_fd)


def leer_archivo(nombre, dir_fd):
    """Lee entero un archivo común, sin seguir enlaces y sin trabarse con FIFOs."""
    fd = os.open(nombre, ABRIR_ARCHIVO, dir_fd=dir_fd)
    try:
        info = os.fstat(fd)
        if stat.S_ISDIR(info.st_mode):
            raise ErrorPanel("es una carpeta, no un archivo")
        if not stat.S_ISREG(info.st_mode):
            raise ErrorPanel("no es un archivo común")
        os.set_blocking(fd, True)
        pedazos = []
        while True:
            pedazo = os.read(fd, 1024 * 1024)
            if not pedazo:
                break
            pedazos.append(pedazo)
        return b"".join(pedazos)
    finally:
        os.close(fd)


def tipo_de(modo):
    if stat.S_ISLNK(modo):
        return "enlace"
    if stat.S_ISREG(modo):
        return "archivo"
    if stat.S_ISDIR(modo):
        return "carpeta"
    return "otro"


def listar(dir_fd):
    """Lista una carpeta ya abierta, sin entrar en subcarpetas ni seguir enlaces.

    Devuelve una lista de (nombre_bytes, tipo, tamaño_o_None, destino_o_None, problema_o_None),
    ordenada por nombre."""
    nombres = sorted(os.fsencode(n) for n in os.listdir(dir_fd))
    cosas = []
    for nombre in nombres:
        try:
            info = os.stat(nombre, dir_fd=dir_fd, follow_symlinks=False)
        except OSError as e:
            cosas.append((nombre, None, None, None, motivo_error(e)))
            continue
        tipo = tipo_de(info.st_mode)
        tamano = info.st_size if tipo == "archivo" else None
        destino = None
        problema = None
        if tipo == "enlace":
            try:
                destino = os.readlink(nombre, dir_fd=dir_fd)
            except OSError as e:
                problema = "no se pudo leer el destino: " + motivo_error(e)
        cosas.append((nombre, tipo, tamano, destino, problema))
    return cosas


# ---------------------------------------------------------------------------
# Página
# ---------------------------------------------------------------------------

ESTILO = """
body { font-family: system-ui, sans-serif; margin: 1.5em auto; max-width: 70em;
       padding: 0 1em; color: #222; background: #fafafa; line-height: 1.4; }
h1 { font-size: 1.6em; }
h2 { font-size: 1.25em; border-bottom: 2px solid #ccc; padding-bottom: .2em; margin-top: 1.8em; }
h3 { font-size: 1.05em; margin-bottom: .3em; }
pre { background: #fff; border: 1px solid #ddd; padding: .6em; overflow-x: auto;
      white-space: pre-wrap; word-break: break-all; }
code { background: #f0f0f0; padding: 0 .2em; word-break: break-all; }
table { border-collapse: collapse; margin: .3em 0 1em; }
th, td { border: 1px solid #ddd; padding: .2em .6em; text-align: left; vertical-align: top; }
th { background: #eee; }
td.num { text-align: right; font-variant-numeric: tabular-nums; }
dl { display: grid; grid-template-columns: max-content 1fr; gap: .2em 1em; }
dt { font-weight: bold; }
dd { margin: 0; }
.aviso { background: #fff4e0; border-left: 4px solid #e0a030; padding: .4em .8em; }
.error { background: #fde8e8; border-left: 4px solid #c33; padding: .4em .8em; }
.nota { color: #666; }
form.mover { display: inline; margin-left: .8em; }
"""


def pagina(titulo, cuerpo):
    return ("<!DOCTYPE html>\n<html lang=\"es\">\n<head>\n<meta charset=\"utf-8\">\n"
            "<title>" + h(titulo) + "</title>\n<style>" + ESTILO + "</style>\n</head>\n"
            "<body>\n" + cuerpo + "\n</body>\n</html>\n")


def pagina_mensaje(titulo, mensaje):
    cuerpo = ("<h1>" + h(titulo) + "</h1>\n<p>" + h(mensaje) + "</p>\n"
              "<p><a href=\"/\">Volver</a></p>")
    return pagina(titulo, cuerpo)


def caja_aviso(texto, clase="aviso"):
    return "<p class=\"%s\">%s</p>" % (clase, h(texto))


def seccion_ultima_corrida(registros):
    """V2 y L4."""
    try:
        dir_fd = abrir_carpeta(registros)
    except FileNotFoundError:
        return caja_aviso(TEXTO_SIN_CORRIDAS)
    except OSError as e:
        return caja_aviso("No se pudo abrir la carpeta de registros %s: %s."
                          % (g4(registros), motivo_error(e)), "error")
    try:
        try:
            nombres = [os.fsencode(n) for n in os.listdir(dir_fd)]
        except OSError as e:
            return caja_aviso("No se pudo leer la carpeta de registros %s: %s."
                              % (g4(registros), motivo_error(e)), "error")
        jsons = [n for n in nombres if n.endswith(b".json")]
        if not jsons:
            return caja_aviso(TEXTO_SIN_CORRIDAS)
        nombre = max(jsons)
        cual = "%s (en %s)" % (g4(nombre), g4(registros))

        try:
            datos = leer_archivo(nombre, dir_fd)
        except (OSError, ErrorPanel) as e:
            return caja_aviso("No se pudo leer el registro %s: %s." % (cual, motivo_error(e)),
                              "error")
    finally:
        os.close(dir_fd)

    try:
        registro = json.loads(datos.decode("utf-8"))
    except UnicodeDecodeError as e:
        return caja_aviso("El registro %s no es JSON válido: no es texto UTF-8 (%s)."
                          % (cual, e.reason), "error")
    except (ValueError, RecursionError) as e:
        return caja_aviso("El registro %s no es JSON válido: %s." % (cual, g4(str(e))),
                          "error")

    problema = revisar_registro(registro)
    if problema:
        return caja_aviso("El registro %s no tiene el formato esperado: %s." % (cual, problema),
                          "error")

    if registro["argumentos"]:
        argumentos = " ".join("<code>%s</code>" % hn(a) for a in registro["argumentos"])
    else:
        argumentos = "<span class=\"nota\">(ninguno)</span>"

    def bloque(texto):
        if texto == "":
            return "<span class=\"nota\">(vacía)</span>"
        return "<pre>%s</pre>" % h(texto_largo(texto))

    return ("<p class=\"nota\">Registro: <code>%s</code></p>\n<dl>\n"
            "<dt>Fecha</dt><dd>%s</dd>\n"
            "<dt>Argumentos</dt><dd>%s</dd>\n"
            "<dt>Carpeta</dt><dd><code>%s</code></dd>\n"
            "<dt>Código de salida</dt><dd>%d</dd>\n"
            "</dl>\n<h3>Salida</h3>\n%s\n<h3>Errores</h3>\n%s"
            % (hn(nombre), hn(registro["fecha"]), argumentos,
               hn(registro["carpeta_actual"]), registro["codigo"],
               bloque(registro["salida"]), bloque(registro["errores"])))


def revisar_registro(registro):
    """Devuelve None si el registro tiene la forma de G7, o el motivo si no."""
    if not isinstance(registro, dict):
        return "no es un objeto JSON"
    for campo in ("fecha", "argumentos", "carpeta_actual", "codigo", "salida", "errores"):
        if campo not in registro:
            return "falta el campo '%s'" % campo
    for campo in ("fecha", "carpeta_actual", "salida", "errores"):
        if not isinstance(registro[campo], str):
            return "el campo '%s' no es texto" % campo
    if not isinstance(registro["argumentos"], list) or not all(
            isinstance(a, str) for a in registro["argumentos"]):
        return "el campo 'argumentos' no es una lista de textos"
    if isinstance(registro["codigo"], bool) or not isinstance(registro["codigo"], int):
        return "el campo 'codigo' no es un número entero"
    return None


def seccion_ultimas_pruebas(corridas):
    """V3."""
    try:
        dir_fd = abrir_carpeta(corridas)
    except FileNotFoundError:
        return caja_aviso(TEXTO_SIN_PRUEBAS)
    except OSError as e:
        return caja_aviso("No se pudo abrir la carpeta de corridas %s: %s."
                          % (g4(corridas), motivo_error(e)), "error")
    try:
        try:
            nombres = sorted((os.fsencode(n) for n in os.listdir(dir_fd)), reverse=True)
        except OSError as e:
            return caja_aviso("No se pudo leer la carpeta de corridas %s: %s."
                              % (g4(corridas), motivo_error(e)), "error")
        for nombre in nombres:
            try:
                info = os.stat(nombre, dir_fd=dir_fd, follow_symlinks=False)
            except OSError:
                continue
            if not stat.S_ISDIR(info.st_mode):
                continue  # los enlaces no se siguen
            try:
                sub_fd = abrir_carpeta(nombre, dir_fd=dir_fd)
            except OSError:
                continue
            try:
                try:
                    os.stat(b"resultado.txt", dir_fd=sub_fd, follow_symlinks=False)
                except OSError:
                    continue  # esta no tiene resultado.txt: se prueba la anterior
                try:
                    datos = leer_archivo(b"resultado.txt", sub_fd)
                except (OSError, ErrorPanel) as e:
                    return caja_aviso("No se pudo leer %s/resultado.txt (en %s): %s."
                                      % (g4(nombre), g4(corridas), motivo_error(e)), "error")
            finally:
                os.close(sub_fd)
            texto = datos.decode("utf-8", "backslashreplace")
            contenido = ("<pre>%s</pre>" % h(texto_largo(texto)) if texto
                         else "<p class=\"nota\">(resultado.txt está vacío)</p>")
            return ("<p>Corrida: <code>%s</code></p>\n%s" % (hn(nombre), contenido))
        return caja_aviso(TEXTO_SIN_PRUEBAS)
    finally:
        os.close(dir_fd)


def enlace_descargar(lugar, nombre):
    """D1 y D2b: el nombre va byte por byte en %XX, y se codifica una vez más al viajar."""
    consulta = urllib.parse.urlencode([
        ("lugar", lugar),
        ("nombre", urllib.parse.quote_from_bytes(nombre, safe="")),
    ])
    return "/descargar?" + consulta


def nombre_corto_lugar(lugar):
    return "raíz" if lugar == "" else lugar


def formulario_mover(lugar, nombre):
    """M1 y D2b: destinos posibles, menos el lugar donde ya está."""
    opciones = "".join("<option value=\"%s\">%s</option>" % (h(d), h(nombre_corto_lugar(d)))
                       for d in ("",) + CAJAS if d != lugar)
    return ("<form class=\"mover\" method=\"post\" action=\"/mover\">"
            "<input type=\"hidden\" name=\"lugar\" value=\"%s\">"
            "<input type=\"hidden\" name=\"nombre\" value=\"%s\">"
            "mover a <select name=\"destino\">%s</select> "
            "<button type=\"submit\">mover</button></form>"
            % (h(lugar), h(urllib.parse.quote_from_bytes(nombre, safe="")), opciones))


def tabla_de(cosas, lugar, publica=False):
    """publica (P4): los enlaces sin su destino y sin los formularios "mover a"."""
    if not cosas:
        return "<p class=\"nota\">(vacía)</p>"
    filas = []
    for nombre, tipo, tamano, destino, problema in cosas:
        if tipo is None:
            celda_tipo = "<span class=\"nota\">(no se pudo ver: %s)</span>" % h(problema)
        elif tipo == "enlace" and publica:
            celda_tipo = "enlace"  # P4: la ruta interna no se publica
        elif tipo == "enlace":
            if destino is not None:
                celda_tipo = "enlace -&gt; <code>%s</code>" % hn(destino)
            else:
                celda_tipo = "enlace -&gt; <span class=\"nota\">(%s)</span>" % h(problema)
        else:
            celda_tipo = h(tipo)
        celda_tamano = "%d bytes" % tamano if tamano is not None else ""
        # D1: solo los archivos comunes tienen "descargar".
        if tipo == "archivo":
            celda_accion = "<a href=\"%s\">descargar</a>" % h(enlace_descargar(lugar, nombre))
            if not publica:
                celda_accion += formulario_mover(lugar, nombre)
        else:
            celda_accion = ""
        filas.append("<tr><td><code>%s</code></td><td>%s</td><td class=\"num\">%s</td>"
                     "<td>%s</td></tr>"
                     % (hn(nombre), celda_tipo, celda_tamano, celda_accion))
    return ("<table>\n<tr><th>Nombre</th><th>Tipo</th><th>Tamaño</th><th></th></tr>\n"
            + "\n".join(filas) + "\n</table>")


def seccion_bandeja(bandeja, publica=False):
    """V4, V5 y V6. publica (P4): sin la ruta de la bandeja, sin subir ni mover, y los
    enlaces sin su destino."""
    partes = []
    if not publica:
        partes.append("<p>Carpeta: <code>%s</code></p>" % hn(bandeja))
        # S1: el formulario de subir; siempre va a la raíz.
        partes.append("<form method=\"post\" action=\"/subir\" "
                      "enctype=\"multipart/form-data\">\n"
                      "<p>Subir un archivo a la raíz de la bandeja (hasta 20 MiB): "
                      "<input type=\"file\" name=\"archivo\"> "
                      "<button type=\"submit\">subir</button></p>\n</form>")
    try:
        if os.path.realpath(bandeja) != bandeja:
            raise ErrorPanel("ya no es una carpeta de verdad en ese lugar (hay un enlace)")
        raiz_fd = abrir_carpeta(bandeja)
    except (OSError, ErrorPanel) as e:
        partes.append(caja_aviso("No se pudo abrir la bandeja: %s." % motivo_error(e), "error"))
        return "\n".join(partes)

    try:
        partes.append("<h3>Raíz</h3>")
        try:
            partes.append(tabla_de(listar(raiz_fd), "", publica))
        except OSError as e:
            partes.append(caja_aviso("No se pudo leer la raíz: %s." % motivo_error(e), "error"))

        for caja in CAJAS:
            partes.append("<h3>%s</h3>" % h(caja))
            try:
                info = os.stat(caja, dir_fd=raiz_fd, follow_symlinks=False)
            except FileNotFoundError:
                partes.append("<p class=\"nota\">(todavía no existe)</p>")
                continue
            except OSError as e:
                partes.append(caja_aviso("No se pudo ver la caja: %s." % motivo_error(e),
                                         "error"))
                continue
            if not stat.S_ISDIR(info.st_mode):
                partes.append(caja_aviso("no es una carpeta de verdad: no se abre"))
                continue
            try:
                caja_fd = abrir_carpeta(caja, dir_fd=raiz_fd)
            except OSError as e:
                if e.errno in (errno.ELOOP, errno.ENOTDIR):
                    partes.append(caja_aviso("no es una carpeta de verdad: no se abre"))
                else:
                    partes.append(caja_aviso("No se pudo abrir la caja: %s." % motivo_error(e),
                                             "error"))
                continue
            try:
                partes.append(tabla_de(listar(caja_fd), caja, publica))
            except OSError as e:
                partes.append(caja_aviso("No se pudo leer la caja: %s." % motivo_error(e),
                                         "error"))
            finally:
                os.close(caja_fd)
    finally:
        os.close(raiz_fd)
    return "\n".join(partes)


def parte_segura(funcion, *argumentos):
    """Si una parte falla de forma inesperada, se avisa y el resto se muestra igual."""
    try:
        return funcion(*argumentos)
    except Exception as e:  # noqa: BLE001
        return caja_aviso("No se pudo mostrar esta parte: %s." % g4(motivo_error(e)), "error")


def pagina_principal(config):
    cuerpo = "\n".join([
        "<h1>Panel</h1>",
        "<section>\n<h2>Última corrida de ordenar</h2>",
        parte_segura(seccion_ultima_corrida, config["registros"]),
        "</section>",
        "<section>\n<h2>Últimas pruebas de ORDENAR</h2>",
        parte_segura(seccion_ultimas_pruebas, config["corridas"]),
        "</section>",
        "<section>\n<h2>Bandeja</h2>",
        parte_segura(seccion_bandeja, config["bandeja"]),
        "</section>",
    ])
    return pagina("Panel", cuerpo)


def pagina_publica(config):
    """P4: solo la parte "Bandeja", para ver y descargar."""
    cuerpo = "\n".join([
        "<h1>Panel</h1>",
        "<p>%s</p>" % h(TEXTO_VISTA_PUBLICA),
        "<section>\n<h2>Bandeja</h2>",
        parte_segura(seccion_bandeja, config["bandeja"], True),
        "</section>",
        "<p><a href=\"/entrar\">%s</a></p>" % h(TEXTO_ENTRAR_PUBLICO),
    ])
    return pagina("Panel", cuerpo)


def pagina_entrar():
    """P7: formulario para escribir la clave. La página no contiene la clave."""
    cuerpo = ("<h1>Entrar al panel</h1>\n"
              "<form method=\"post\" action=\"/entrar\" "
              "enctype=\"application/x-www-form-urlencoded\">\n"
              "<p><label>Clave: <input type=\"password\" name=\"clave\" "
              "autocomplete=\"current-password\"></label> "
              "<button type=\"submit\">entrar</button></p>\n</form>\n"
              "<p class=\"nota\">La clave es la que muestra la consola del panel.</p>\n"
              "<p><a href=\"/\">Volver</a></p>")
    return pagina("Entrar al panel", cuerpo)


def es_pedido_publico(metodo, camino):
    """P3: lo único que se puede hacer sin la cookie, con --publico."""
    return ((metodo == "GET" and camino in ("/", "/descargar", "/entrar"))
            or (metodo == "POST" and camino == "/entrar"))


# ---------------------------------------------------------------------------
# Pedidos
# ---------------------------------------------------------------------------

def pares_de_consulta(consulta):
    """Separa una consulta (lo que va después de '?') en pares (nombre, valor)."""
    pares = []
    for pieza in consulta.split("&"):
        if not pieza:
            continue
        nombre, _, valor = pieza.partition("=")
        pares.append((urllib.parse.unquote_plus(nombre), urllib.parse.unquote_plus(valor)))
    return pares


def un_valor(pares, campo):
    """El valor de un campo que tiene que venir exactamente una vez."""
    valores = [v for n, v in pares if n == campo]
    if not valores:
        raise Rechazo(400, "Pedido mal armado", "Falta el campo '%s'." % campo)
    if len(valores) > 1:
        raise Rechazo(400, "Pedido mal armado", "El campo '%s' viene más de una vez." % campo)
    return valores[0]


def validar_lugar(lugar):
    """El lugar es vacío (la raíz) o una de las cuatro cajas."""
    if lugar != "" and lugar not in CAJAS:
        raise Rechazo(400, "Lugar inválido",
                      "El lugar %s no es la raíz ni una de las cajas (%s)."
                      % (g4(lugar), ", ".join(CAJAS)))
    return lugar


def nombre_del_pedido(texto):
    """D2b: segunda decodificación, para recuperar los bytes exactos; y D3: nombre válido."""
    nombre = urllib.parse.unquote_to_bytes(texto)
    if nombre == b"":
        raise Rechazo(400, "Nombre inválido", "Falta el nombre del archivo.")
    if nombre in (b".", b".."):
        raise Rechazo(400, "Nombre inválido", "El nombre no puede ser '.' ni '..'.")
    if b"/" in nombre:
        raise Rechazo(400, "Nombre inválido",
                      "El nombre %s tiene una barra (/): solo se aceptan nombres de "
                      "la lista, sin carpetas." % g4(nombre))
    if b"\x00" in nombre:
        raise Rechazo(400, "Nombre inválido", "El nombre tiene un carácter nulo.")
    return nombre


def nombre_lugar(lugar):
    return "la raíz de la bandeja" if lugar == "" else "la caja " + lugar


def abrir_lugar(bandeja, lugar):
    """Abre la raíz o una caja, que tiene que ser una carpeta de verdad (no un enlace)."""
    if os.path.realpath(bandeja) != bandeja:
        raise Rechazo(500, "Falla del sistema",
                      "La bandeja ya no es una carpeta de verdad en ese lugar (hay un enlace).")
    try:
        raiz_fd = abrir_carpeta(bandeja)
    except OSError as e:
        raise Rechazo(500, "Falla del sistema",
                      "No se pudo abrir la bandeja: %s." % motivo_error(e))
    if lugar == "":
        return raiz_fd
    try:
        try:
            info = os.stat(lugar, dir_fd=raiz_fd, follow_symlinks=False)
        except OSError as e:
            codigo, titulo = codigo_para(e)
            raise Rechazo(codigo, titulo,
                          "No se pudo ver %s: %s." % (nombre_lugar(lugar), motivo_error(e)))
        if not stat.S_ISDIR(info.st_mode):
            raise Rechazo(409, "No se puede",
                          "%s no es una carpeta de verdad: no se abre."
                          % nombre_lugar(lugar).capitalize())
        try:
            return abrir_carpeta(lugar, dir_fd=raiz_fd)
        except OSError as e:
            if e.errno in (errno.ELOOP, errno.ENOTDIR):
                raise Rechazo(409, "No se puede",
                              "%s no es una carpeta de verdad: no se abre."
                              % nombre_lugar(lugar).capitalize())
            codigo, titulo = codigo_para(e)
            raise Rechazo(codigo, titulo,
                          "No se pudo abrir %s: %s." % (nombre_lugar(lugar), motivo_error(e)))
    finally:
        os.close(raiz_fd)


def nombre_sugerido(nombre):
    """D4: el mismo nombre, con cada byte inválido y cada carácter de control cambiado por _."""
    partes = []
    for c in nombre.decode("utf-8", "surrogateescape"):
        o = ord(c)
        if o < 32 or o == 127 or 0xDC80 <= o <= 0xDCFF:
            partes.append("_")
        else:
            partes.append(c)
    return "".join(partes).encode("utf-8")


FALLAS_DE_FORMULARIO = {
    email.errors.NoBoundaryInMultipartDefect: "le falta el separador (boundary)",
    email.errors.StartBoundaryNotFoundDefect: "no se encontró el primer separador",
    email.errors.CloseBoundaryNotFoundDefect: "le falta el cierre",
    email.errors.MultipartInvariantViolationDefect: "no se puede leer como multipart",
}


def formulario_invalido(motivo):
    return Rechazo(400, "Formulario inválido",
                   "El formulario no se pudo usar: %s. No se escribió nada." % motivo)


def disposicion_de(parte):
    """Lee la cabecera Content-Disposition de una parte tal como llegó.

    Devuelve (tipo, {parametro: valor}), o None si la parte no la tiene. Se usa la
    cabecera cruda (raw_items): ahí los bytes que no son ASCII quedan como sustitutos
    (surrogateescape) y se pueden recuperar exactos. get_param, con compat32, los
    cambia por U+FFFD. Dentro de las comillas no se interpreta nada: los navegadores
    no escapan la barra invertida (y cambian las comillas por %22)."""
    crudas = [valor for clave, valor in parte.raw_items()
              if clave.lower() == "content-disposition"]
    if not crudas:
        return None
    if len(crudas) > 1:
        raise formulario_invalido("una parte trae más de una cabecera Content-Disposition")
    cruda = crudas[0]
    mal_armada = formulario_invalido("una parte tiene la cabecera Content-Disposition "
                                     "mal armada")
    if "\r" in cruda or "\n" in cruda:
        raise mal_armada

    tipo, _, resto = cruda.partition(";")
    parametros = {}
    while True:
        resto = resto.lstrip(" \t")
        if not resto:
            break
        nombre, igual, despues = resto.partition("=")
        nombre = nombre.strip().lower()
        if not igual or not nombre:
            raise mal_armada
        despues = despues.lstrip(" \t")
        if despues.startswith('"'):
            fin = despues.find('"', 1)
            if fin < 0:
                raise mal_armada  # comillas sin cerrar
            valor = despues[1:fin]
            resto = despues[fin + 1:].lstrip(" \t")
            if resto and not resto.startswith(";"):
                raise mal_armada
            resto = resto[1:]
        else:
            valor, _, resto = despues.partition(";")
            valor = valor.strip()
        if nombre in parametros:
            raise mal_armada  # parámetro repetido
        parametros[nombre] = valor
    return tipo.strip().lower(), parametros


def leer_formulario(tipo, cuerpo):
    """S2 y S2b: lee el formulario con el paquete email. Devuelve (nombre_bytes, contenido)."""
    if "\r" in tipo or "\n" in tipo:
        raise formulario_invalido("la cabecera Content-Type está mal armada")
    mensaje = email.parser.BytesParser(policy=email.policy.compat32).parsebytes(
        b"Content-Type: " + tipo.encode("latin-1", "replace") + b"\r\n"
        b"MIME-Version: 1.0\r\n\r\n" + cuerpo)
    if mensaje.get_content_type() != "multipart/form-data":
        raise formulario_invalido("no es multipart/form-data")
    if not mensaje.get_boundary():
        raise formulario_invalido("le falta el separador (boundary)")
    for falla in mensaje.defects:
        for clase, motivo in FALLAS_DE_FORMULARIO.items():
            if isinstance(falla, clase):
                raise formulario_invalido(motivo)
    if not mensaje.is_multipart():
        raise formulario_invalido("no se puede leer como multipart")

    partes = []
    for parte in mensaje.get_payload():
        # Una parte con fallas (por ejemplo, una cabecera cortada por un salto de línea)
        # no se puede leer bien: el formulario entero se rechaza.
        if parte.defects:
            raise formulario_invalido("una parte tiene una cabecera mal armada")
        disposicion = disposicion_de(parte)
        if disposicion is None or disposicion[0] != "form-data":
            continue
        if disposicion[1].get("name") == "archivo":
            partes.append((parte, disposicion[1]))
    if not partes:
        raise formulario_invalido("no trae ninguna parte llamada 'archivo'")
    if len(partes) > 1:
        raise formulario_invalido("trae más de una parte llamada 'archivo'")
    parte, parametros = partes[0]
    if parte.is_multipart():
        raise formulario_invalido("la parte 'archivo' no es un archivo")

    nombre = parametros.get("filename")
    if nombre is None:
        raise formulario_invalido("la parte 'archivo' no trae el nombre del archivo")
    # En la cabecera cruda, cada byte que no es ASCII quedó como sustituto
    # (surrogateescape): así se recuperan los bytes exactos que mandó el navegador.
    try:
        nombre = nombre.encode("ascii", "surrogateescape")
    except UnicodeEncodeError:
        raise formulario_invalido("no se pudo leer el nombre del archivo")
    if nombre == b"":
        # K11: se apretó "subir" sin elegir archivo.
        raise Rechazo(400, "No elegiste ningún archivo",
                      "No elegiste ningún archivo para subir. Elegí uno y volvé a "
                      "apretar \"subir\". No se escribió nada.")
    contenido = parte.get_payload(decode=True)
    if contenido is None:
        contenido = b""
    return nombre, contenido


def validar_nombre_subido(nombre):
    """S5."""
    def rechazo(motivo):
        return Rechazo(400, "Nombre inválido",
                       "El nombre %s no se puede usar: %s. No se escribió nada."
                       % (g4(nombre), motivo))
    if nombre in (b".", b".."):
        raise rechazo("no puede ser '.' ni '..'")
    if b"/" in nombre:
        raise rechazo("tiene una barra (/)")
    if any(b < 32 or b == 127 for b in nombre):
        raise rechazo("tiene caracteres de control")
    if len(nombre) > MAXIMO_NOMBRE:
        raise rechazo("pasa de %d bytes" % MAXIMO_NOMBRE)
    if nombre in (c.encode("ascii") for c in CAJAS):
        raise rechazo("es el nombre de una caja")


def letras(n):
    """1 -> A, 26 -> Z, 27 -> AA, 28 -> AB..."""
    texto = ""
    while n > 0:
        n, resto = divmod(n - 1, 26)
        texto = chr(ord("A") + resto) + texto
    return texto.encode("ascii")


def nombres_posibles(nombre):
    """L1: el nombre, y después _A, _B... _Z, _AA... antes de la extensión, sin límite.

    La extensión empieza en el último punto; un nombre sin punto, o con un solo punto
    al principio (un oculto como .config), no tiene extensión."""
    yield nombre
    punto = nombre.rfind(b".")
    if punto <= 0:
        base, extension = nombre, b""
    else:
        base, extension = nombre[:punto], nombre[punto:]
    n = 1
    while True:
        yield base + b"_" + letras(n) + extension
        n += 1


def guardar_subida(bandeja, reserva, nombre, contenido):
    """S4, S6, S7 y L1. Devuelve el nombre con el que quedó guardado."""
    raiz_fd = abrir_lugar(bandeja, "")
    try:
        # S4: lo disponible para el usuario (Avail de df).
        try:
            disco = os.fstatvfs(raiz_fd)
        except OSError as e:
            raise Rechazo(500, "Falla del sistema",
                          "No se pudo medir el espacio libre: %s. No se escribió nada."
                          % motivo_error(e))
        libre = disco.f_bavail * disco.f_frsize
        if libre - len(contenido) < reserva:
            raise Rechazo(507, "No hay espacio suficiente",
                          "No hay espacio suficiente: quedan %d bytes libres, el archivo ocupa "
                          "%d y tienen que quedar al menos %d de reserva. No se escribió nada."
                          % (libre, len(contenido), reserva))

        for posible in nombres_posibles(nombre):
            if len(posible) > MAXIMO_NOMBRE:
                raise Rechazo(400, "Nombre demasiado largo",
                              "Ya había algo llamado %s, y el nombre con sufijo pasaría de %d "
                              "bytes. No se escribió nada." % (g4(nombre), MAXIMO_NOMBRE))
            # S6: modo exclusivo y sin seguir enlaces; falla si ya hay algo con ese nombre,
            # aunque sea un enlace roto, o si apareció en el último instante.
            try:
                fd = os.open(posible,
                             os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                             0o644, dir_fd=raiz_fd)
            except FileExistsError:
                continue
            except OSError as e:
                codigo, titulo = codigo_para(e)
                raise Rechazo(codigo, titulo,
                              "No se pudo crear %s en la raíz de la bandeja: %s. "
                              "No se escribió nada." % (g4(posible), motivo_error(e)))
            try:
                vista = memoryview(contenido)
                while vista:
                    escritos = os.write(fd, vista)
                    vista = vista[escritos:]
            except OSError as e:
                codigo = 507 if e.errno in (errno.ENOSPC, errno.EDQUOT) else 500
                raise Rechazo(codigo, "No se pudo terminar de guardar",
                              "No se pudo terminar de guardar %s: %s. El archivo quedó "
                              "incompleto en la bandeja (el panel no borra nada)."
                              % (g4(posible), motivo_error(e)))
            finally:
                os.close(fd)
            return posible
    finally:
        os.close(raiz_fd)


RENAME_NOREPLACE = 1  # de <linux/fs.h>
_renameat2 = None


def renombrar_sin_pisar(origen_fd, nombre, destino_fd, nuevo):
    """Mueve sin pisar nunca (M6, X2): renameat2 con RENAME_NOREPLACE falla con EEXIST si
    en el destino ya hay algo con ese nombre, aunque aparezca en el último instante.
    os.rename pisaría, y link + unlink está prohibido (X1). No sigue enlaces (X5)."""
    global _renameat2
    if _renameat2 is None:
        try:
            libc = ctypes.CDLL(None, use_errno=True)
            funcion = libc.renameat2
        except (OSError, AttributeError):
            raise OSError(errno.ENOSYS, "este sistema no permite mover sin riesgo de pisar")
        funcion.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p,
                            ctypes.c_uint]
        funcion.restype = ctypes.c_int
        _renameat2 = funcion
    if _renameat2(origen_fd, nombre, destino_fd, nuevo, RENAME_NOREPLACE) != 0:
        numero = ctypes.get_errno()
        raise OSError(numero, os.strerror(numero))


def validar_destino(destino):
    """M4: el destino es vacío (la raíz) o una de las cuatro cajas."""
    if destino != "" and destino not in CAJAS:
        raise Rechazo(400, "Destino inválido",
                      "El destino %s no es la raíz ni una de las cajas (%s). No se movió nada."
                      % (g4(destino), ", ".join(CAJAS)))
    return destino


def abrir_destino(bandeja, destino):
    """M4: si el destino es una caja que no existe, la crea (solo esa, con mkdir).
    Si existe pero no es una carpeta de verdad (archivo o enlace): 409 (lo da abrir_lugar)."""
    if destino != "":
        raiz_fd = abrir_lugar(bandeja, "")
        try:
            os.mkdir(destino, 0o755, dir_fd=raiz_fd)
        except FileExistsError:
            pass  # ya hay algo con ese nombre: abrir_lugar dice si sirve
        except OSError as e:
            codigo, titulo = codigo_para(e)
            raise Rechazo(codigo, titulo, "No se pudo crear la caja %s: %s. No se movió nada."
                          % (destino, motivo_error(e)))
        finally:
            os.close(raiz_fd)
    return abrir_lugar(bandeja, destino)


def iguales(dado, clave):
    return secrets.compare_digest(dado.encode("utf-8", "surrogatepass"),
                                  clave.encode("utf-8"))


def ocultar_clave(linea, clave):
    """A8: en la consola la clave nunca aparece."""
    palabras = linea.split(" ")
    for i, palabra in enumerate(palabras):
        if "?" in palabra:
            camino, _, consulta = palabra.partition("?")
            piezas = []
            for pieza in consulta.split("&"):
                nombre = urllib.parse.unquote_plus(pieza.partition("=")[0])
                piezas.append("entrar=[oculta]" if nombre == "entrar" else pieza)
            palabras[i] = camino + "?" + "&".join(piezas)
    linea = " ".join(palabras).replace(clave, "[oculta]")
    if clave in urllib.parse.unquote_plus(linea):
        return "(pedido con la clave [oculta])"
    return linea


class LectorConPlazo(io.RawIOBase):
    """Lee del socket con un plazo total (A15), no un plazo entre pedazos."""

    def __init__(self, conexion, limite):
        self.conexion = conexion
        self.limite = limite
        self.recibidos = 0

    def readable(self):
        return True

    def readinto(self, destino):
        resto = self.limite - time.monotonic()
        if resto <= 0:
            raise TimeoutError("se venció el plazo del pedido")
        self.conexion.settimeout(resto)
        n = self.conexion.recv_into(destino)
        self.recibidos += n
        return n


class EscritorSocket(io.BufferedIOBase):
    def __init__(self, conexion):
        self.conexion = conexion

    def writable(self):
        return True

    def write(self, datos):
        self.conexion.settimeout(PLAZO_RESPUESTA)
        try:
            self.conexion.sendall(datos)
        except TimeoutError:
            raise ConnectionAbortedError("el navegador no recibió la respuesta a tiempo")
        return len(datos)


class Atendedor(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"  # una conexión, un pedido
    server_version = "panel"
    sys_version = ""

    def version_string(self):
        return "panel"

    # --- conexión -----------------------------------------------------------

    def setup(self):
        self.connection = self.request
        self.lector = LectorConPlazo(self.connection, time.monotonic() + PLAZO_PEDIDO)
        self.rfile = io.BufferedReader(self.lector)
        self.wfile = EscritorSocket(self.connection)
        self.respondido = False
        self.requestline = ""
        self.command = ""

    def finish(self):
        for archivo in (self.wfile, self.rfile):
            try:
                archivo.close()
            except OSError:
                pass

    def handle(self):
        self.close_connection = True
        self.handle_one_request()

    def handle_one_request(self):
        try:
            self.raw_requestline = self.rfile.readline(65537)
            if len(self.raw_requestline) > 65536:
                self.requestline = ""
                self.request_version = ""
                self.command = ""
                self.send_error(414)
                return
            if not self.raw_requestline:
                return
            if not self.parse_request():
                return
            self.atender()
        except TimeoutError:
            # A15: no se escribe nada al navegador; se sigue con el próximo pedido.
            if self.lector.recibidos:
                self.anotar("cortado: no llegó entero en %d segundos" % PLAZO_PEDIDO)
        except ConnectionError:
            pass

    # --- consola (A8) ---------------------------------------------------------

    def anotar(self, resultado):
        clave = self.server.clave
        linea = ocultar_clave(self.requestline or "", clave)
        linea = g4(linea.encode("latin-1", "replace"))
        if self.server.publico is None:
            texto = "%s %s -> %s" % (time.strftime("%H:%M:%S"), linea, resultado)
        else:
            # A8 (etapa 5): la línea empieza con el Host que trajo el pedido, entre corchetes.
            cabeceras = getattr(self, "headers", None)
            hosts = (cabeceras.get_all("Host") or []) if cabeceras is not None else []
            host = ",".join(hosts).replace(clave, "[oculta]")
            texto = "[%s] %s -> %s (%s)" % (g4(host.encode("latin-1", "replace")), linea,
                                            resultado, time.strftime("%H:%M:%S"))
        try:
            print(texto, flush=True)
        except (OSError, ValueError):
            pass

    def log_request(self, code="-", size="-"):
        try:
            code = int(code)
        except (TypeError, ValueError):
            pass
        self.anotar(str(code))

    def log_error(self, formato, *argumentos):
        pass

    def log_message(self, formato, *argumentos):
        pass

    # --- respuestas -----------------------------------------------------------

    def responder(self, codigo, html_pagina, cabeceras=()):
        datos = html_pagina.encode("utf-8")
        self.respondido = True
        self.send_response(codigo)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(datos)))
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        for nombre, valor in cabeceras:
            self.send_header(nombre, valor)
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(datos)

    def error(self, codigo, titulo, mensaje):
        self.responder(codigo, pagina_mensaje(titulo, mensaje))

    def send_error(self, code, message=None, explain=None):
        """Errores que detecta http.server al leer el pedido: misma forma que los demás."""
        self.close_connection = True
        mensajes = {
            400: ("Pedido mal armado", "El pedido está mal armado."),
            414: ("Dirección demasiado larga", "La dirección del pedido es demasiado larga."),
            431: ("Cabeceras demasiado grandes", "El pedido trae demasiadas cabeceras o "
                                                  "cabeceras demasiado largas."),
            501: ("Método no usado", "El panel no usa ese método."),
            505: ("Versión no soportada", "El panel no entiende esa versión de HTTP."),
        }
        titulo, mensaje = mensajes.get(int(code), ("Error", "El pedido no se pudo atender."))
        self.responder(int(code), pagina_mensaje(titulo, mensaje))

    # --- quién puede entrar (A9 a A12) -------------------------------------------

    def host_valido(self):
        valores = self.headers.get_all("Host") or []
        puerto = self.server.puerto
        validos = ["localhost:%d" % puerto, "127.0.0.1:%d" % puerto]
        if self.server.publico is not None:
            validos.append(self.server.publico)  # P1: exactamente NOMBRE, sin puerto
        return len(valores) == 1 and valores[0] in validos

    def host_es_publico(self):
        """Si el pedido llegó con Host = NOMBRE (ya pasó A9: hay una sola cabecera Host)."""
        return (self.server.publico is not None
                and self.headers.get("Host") == self.server.publico)

    def origen_valido(self):
        valores = self.headers.get_all("Origin") or []
        puerto = self.server.puerto
        validos = ["http://localhost:%d" % puerto, "http://127.0.0.1:%d" % puerto]
        if self.server.publico is not None:
            validos.append("https://" + self.server.publico)
        return len(valores) == 1 and valores[0] in validos

    def cookie_valida(self):
        valida = False
        for cabecera in self.headers.get_all("Cookie") or []:
            for pieza in cabecera.split(";"):
                nombre, signo, valor = pieza.strip().partition("=")
                if signo and nombre.strip() == "panel":
                    # Se comparan todas, sin cortar antes, con compare_digest.
                    if iguales(valor.strip(), self.server.clave):
                        valida = True
        return valida

    # --- atender ----------------------------------------------------------------

    def atender(self):
        try:
            self.atender_sin_proteger()
        except (ConnectionError, TimeoutError):
            raise
        except Rechazo as r:
            if not self.respondido:
                self.error(r.codigo, r.titulo, r.mensaje)
        except Exception as e:  # noqa: BLE001 -- nunca un Traceback (G3)
            if not self.respondido:
                self.error(500, "Falla del sistema",
                           "Falla del sistema: %s." % g4(motivo_error(e)))

    def atender_sin_proteger(self):
        # A9: nombre del sitio.
        if not self.host_valido():
            if self.server.publico is None:
                permitidos = "localhost:%d o 127.0.0.1:%d" % (self.server.puerto,
                                                              self.server.puerto)
            else:
                permitidos = "localhost:%d, 127.0.0.1:%d o %s" % (
                    self.server.puerto, self.server.puerto, self.server.publico)
            return self.error(403, "Nombre del sitio no permitido",
                              "Este panel solo atiende pedidos dirigidos a %s." % permitidos)

        camino, _, consulta = self.path.partition("?")
        pares = pares_de_consulta(consulta)

        # A10: entrar.
        if self.command == "GET" and camino == "/" and any(n == "entrar" for n, _ in pares):
            return self.entrar(pares)

        # A11: cookie. P3: con --publico, sin la cookie solo se puede ver, descargar y
        # entrar; todo lo demás, 403 sin leer el cuerpo.
        con_clave = self.cookie_valida()
        if not con_clave and (self.server.publico is None
                              or not es_pedido_publico(self.command, camino)):
            return self.error(403, "Falta la clave", TEXTO_FALTA_CLAVE)

        # A12: origen de los POST.
        if self.command == "POST" and not self.origen_valido():
            return self.error(403, "Origen no permitido",
                              "Este pedido no viene de una página del panel.")

        if self.command not in ("GET", "POST"):
            return self.error(501, "Método no usado",
                              "El panel no usa el método %s." % g4(self.command))

        # P7: /entrar existe solo con --publico (sin --publico, da 404 con la cookie buena).
        if self.server.publico is not None and camino == "/entrar":
            if self.command == "GET":
                return self.responder(200, pagina_entrar())
            return self.entrar_por_formulario()

        if self.command == "GET" and camino == "/":
            if not con_clave:
                return self.responder(200, pagina_publica(self.server.config))  # P4
            return self.responder(200, pagina_principal(self.server.config))

        if self.command == "GET" and camino == "/descargar":
            return self.descargar(pares)

        if not con_clave:  # no llega acá (P3), pero por las dudas
            return self.error(403, "Falta la clave", TEXTO_FALTA_CLAVE)

        if self.command == "POST" and camino == "/subir":
            return self.subir()

        if self.command == "POST" and camino == "/mover":
            return self.mover()

        return self.error(404, "No encontrado", "Esa dirección no existe en el panel.")

    def mover(self):
        """Etapa 4: M1 a M8 y L2."""
        largo = self.largo_del_pedido()
        cuerpo = self.rfile.read(largo) if largo else b""
        if len(cuerpo) < largo:
            raise Rechazo(400, "Pedido mal armado",
                          "Llegaron %d bytes de los %d que decía Content-Length. "
                          "No se movió nada." % (len(cuerpo), largo))
        tipos = self.headers.get_all("Content-Type") or []
        if (len(tipos) != 1 or tipos[0].partition(";")[0].strip().lower()
                != "application/x-www-form-urlencoded"):
            raise Rechazo(400, "Pedido mal armado",
                          "El formulario no es application/x-www-form-urlencoded. "
                          "No se movió nada.")
        pares = pares_de_consulta(cuerpo.decode("latin-1"))

        # M3 y M4: lugar, nombre y destino válidos (sin tocar el disco todavía).
        lugar = validar_lugar(un_valor(pares, "lugar"))
        nombre = nombre_del_pedido(un_valor(pares, "nombre"))
        destino = validar_destino(un_valor(pares, "destino"))
        if destino == lugar:
            raise Rechazo(400, "Destino inválido",
                          "El destino es el mismo lugar donde ya está. No se movió nada.")
        # M5, antes que M6.
        if destino == "" and nombre in (c.encode("ascii") for c in CAJAS):
            raise Rechazo(400, "Nombre inválido",
                          "No se puede mover a la raíz un archivo que se llama como una caja "
                          "(%s). No se movió nada." % g4(nombre))
        cual = "%s (en %s)" % (g4(nombre), nombre_lugar(lugar))
        bandeja = self.server.config["bandeja"]

        origen_fd = abrir_lugar(bandeja, lugar)
        try:
            # M3: un archivo común, no un enlace. O_PATH no pide permiso de lectura para
            # mover, y con O_NOFOLLOW falla si en el último instante pasó a ser un enlace.
            try:
                info = os.stat(nombre, dir_fd=origen_fd, follow_symlinks=False)
            except OSError as e:
                codigo, titulo = codigo_para(e)
                raise Rechazo(codigo, titulo, "No se pudo ver %s: %s. No se movió nada."
                              % (cual, motivo_error(e)))
            tipo = tipo_de(info.st_mode)
            if tipo != "archivo":
                que_es = {"enlace": "un enlace (los enlaces no se siguen)",
                          "carpeta": "una carpeta"}.get(tipo, "algo que no es un archivo común")
                raise Rechazo(409, "No se puede",
                              "%s es %s: no se mueve." % (cual, que_es))
            try:
                fd = os.open(nombre, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=origen_fd)
            except OSError as e:
                codigo, titulo = codigo_para(e)
                raise Rechazo(codigo, titulo, "No se pudo abrir %s: %s. No se movió nada."
                              % (cual, motivo_error(e)))
            try:
                info = os.fstat(fd)
            finally:
                os.close(fd)
            if not stat.S_ISREG(info.st_mode):
                raise Rechazo(409, "No se puede",
                              "%s ya no es un archivo común: no se mueve." % cual)

            destino_fd = abrir_destino(bandeja, destino)
            try:
                final = self.renombrar(origen_fd, nombre, destino_fd, destino, info, cual)
            finally:
                os.close(destino_fd)
        finally:
            os.close(origen_fd)

        if final == nombre:
            mensaje = "Movido: %s de %s a %s" % (g4(nombre), nombre_corto_lugar(lugar),
                                                  nombre_corto_lugar(destino))
        else:
            mensaje = ("Movido como %s de %s a %s: ya había algo llamado %s"
                       % (g4(final), nombre_corto_lugar(lugar), nombre_corto_lugar(destino),
                          g4(nombre)))
        return self.responder(200, pagina_mensaje("Movido", mensaje))

    def renombrar(self, origen_fd, nombre, destino_fd, destino, info, cual):
        """M6, M7 y L2. Devuelve el nombre con el que quedó en el destino."""
        for posible in nombres_posibles(nombre):
            if len(posible) > MAXIMO_NOMBRE:
                raise Rechazo(400, "Nombre demasiado largo",
                              "En %s ya había algo llamado %s, y el nombre con sufijo pasaría "
                              "de %d bytes. No se movió nada."
                              % (nombre_lugar(destino), g4(nombre), MAXIMO_NOMBRE))
            try:
                renombrar_sin_pisar(origen_fd, nombre, destino_fd, posible)
            except FileExistsError:
                continue  # ocupado (aunque sea un enlace roto): se prueba el siguiente
            except OSError as e:
                if e.errno == errno.EXDEV:
                    raise Rechazo(409, "No se puede",
                                  "%s está en otro disco: no se mueve. No se movió nada."
                                  % nombre_lugar(destino).capitalize())
                codigo, titulo = codigo_para(e)
                raise Rechazo(codigo, titulo, "No se pudo mover %s: %s. No se movió nada."
                              % (cual, motivo_error(e)))
            # Se comprueba que lo que se movió es el mismo archivo que se revisó; si en el
            # último instante lo cambiaron por otra cosa, se devuelve a su lugar.
            try:
                movido = os.stat(posible, dir_fd=destino_fd, follow_symlinks=False)
            except OSError:
                movido = None
            if movido is None or (movido.st_dev, movido.st_ino) != (info.st_dev, info.st_ino):
                try:
                    renombrar_sin_pisar(destino_fd, posible, origen_fd, nombre)
                    devuelto = "Se devolvió a su lugar."
                except OSError as e:
                    devuelto = ("No se pudo devolver a su lugar (%s): quedó en %s como %s."
                                % (motivo_error(e), nombre_lugar(destino), g4(posible)))
                raise Rechazo(409, "No se puede",
                              "%s cambió mientras se movía. %s" % (cual, devuelto))
            return posible

    def largo_del_pedido(self, maximo=MAXIMO_SUBIDA,
                         cuanto="20 MiB, contando el formulario entero",
                         final=" No se escribió nada."):
        """S3 (y P7): Content-Length obligatorio y de hasta `maximo` bytes (se mira antes de
        leer nada)."""
        valores = self.headers.get_all("Content-Length") or []
        if not valores:
            raise Rechazo(411, "Falta el tamaño",
                          "El pedido no dice su tamaño (Content-Length)." + final)
        if len(valores) > 1 or not solo_digitos(valores[0].strip()):
            raise Rechazo(400, "Pedido mal armado",
                          "El tamaño del pedido (Content-Length) no es válido." + final)
        if self.headers.get_all("Transfer-Encoding"):
            raise Rechazo(400, "Pedido mal armado",
                          "El pedido trae Content-Length y Transfer-Encoding a la vez." + final)
        largo = int(valores[0].strip())
        if largo > maximo:
            raise Rechazo(413, "Demasiado grande",
                          "El pedido ocupa %d bytes y el máximo es %d (%s)."
                          % (largo, maximo, cuanto) + final)
        return largo

    def subir(self):
        """Etapa 3: S1 a S8, L1 y L3. Siempre a la raíz de la bandeja."""
        largo = self.largo_del_pedido()
        cuerpo = self.rfile.read(largo) if largo else b""
        if len(cuerpo) < largo:
            raise formulario_invalido("llegaron %d bytes de los %d que decía Content-Length"
                                      % (len(cuerpo), largo))
        tipos = self.headers.get_all("Content-Type") or []
        if len(tipos) != 1:
            raise formulario_invalido("no es multipart/form-data")

        nombre, contenido = leer_formulario(tipos[0], cuerpo)
        validar_nombre_subido(nombre)
        config = self.server.config
        final = guardar_subida(config["bandeja"], config["reserva"], nombre, contenido)

        if final == nombre:
            mensaje = "Subido: %s (%d bytes)" % (g4(final), len(contenido))
        else:
            mensaje = ("Subido como %s (%d bytes): ya había algo llamado %s"
                       % (g4(final), len(contenido), g4(nombre)))
        return self.responder(200, pagina_mensaje("Subido", mensaje))

    def descargar(self, pares):
        """Etapa 2: D1 a D5. No cambia nada en el disco."""
        lugar = validar_lugar(un_valor(pares, "lugar"))
        nombre = nombre_del_pedido(un_valor(pares, "nombre"))
        cual = "%s (en %s)" % (g4(nombre), nombre_lugar(lugar))

        dir_fd = abrir_lugar(self.server.config["bandeja"], lugar)
        try:
            try:
                info = os.stat(nombre, dir_fd=dir_fd, follow_symlinks=False)
            except OSError as e:
                codigo, titulo = codigo_para(e)
                raise Rechazo(codigo, titulo, "No se pudo ver %s: %s." % (cual, motivo_error(e)))
            tipo = tipo_de(info.st_mode)
            if tipo != "archivo":
                que_es = {"enlace": "un enlace (los enlaces no se siguen)",
                          "carpeta": "una carpeta"}.get(tipo, "algo que no es un archivo común")
                raise Rechazo(409, "No se puede",
                              "%s es %s: no se descarga." % (cual, que_es))
            # O_NOFOLLOW: falla si en el último instante pasó a ser un enlace.
            try:
                fd = os.open(nombre, ABRIR_ARCHIVO, dir_fd=dir_fd)
            except OSError as e:
                codigo, titulo = codigo_para(e)
                raise Rechazo(codigo, titulo,
                              "No se pudo abrir %s: %s." % (cual, motivo_error(e)))
        finally:
            os.close(dir_fd)

        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise Rechazo(409, "No se puede",
                              "%s ya no es un archivo común: no se descarga." % cual)
            os.set_blocking(fd, True)
            sugerido = urllib.parse.quote_from_bytes(nombre_sugerido(nombre), safe="")

            self.respondido = True
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + sugerido)
            self.send_header("Content-Length", str(info.st_size))
            self.send_header("Content-Security-Policy", CSP)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()

            restante = info.st_size
            while restante > 0:
                pedazo = os.read(fd, min(1024 * 1024, restante))
                if not pedazo:
                    # Se achicó mientras se mandaba: se corta, para no mandar algo incompleto
                    # como si estuviera entero.
                    raise ConnectionAbortedError("el archivo cambió mientras se descargaba")
                self.wfile.write(pedazo)
                restante -= len(pedazo)
        finally:
            os.close(fd)

    def dar_cookie(self, segura):
        """303 a / con la cookie panel (A10 y P7). segura: con Secure (Host = NOMBRE)."""
        cookie = "panel=%s; HttpOnly; SameSite=Strict; Path=/" % self.server.clave
        if segura:
            cookie += "; Secure"
        return self.responder(
            303,
            pagina("Entrando", "<p>Entrando al panel… <a href=\"/\">Seguir</a></p>"),
            (("Location", "/"), ("Set-Cookie", cookie)),
        )

    def entrar(self, pares):
        # A10: con Host = NOMBRE, 403 sin Set-Cookie aunque la clave sea buena (por internet
        # se entra con P7).
        if self.host_es_publico():
            return self.error(403, "Por acá no se entra",
                              "Desde internet la clave no va en la dirección: entrá en "
                              "/entrar y escribí la clave.")
        valores = [v for n, v in pares if n == "entrar"]
        if len(valores) == 1 and iguales(valores[0], self.server.clave):
            return self.dar_cookie(False)
        return self.error(403, "Clave incorrecta",
                          "La clave no es correcta. Entrá con el enlace que muestra "
                          "la consola del panel.")

    def entrar_por_formulario(self):
        """P7: POST /entrar (A12 ya se comprobó). El cuerpo nunca se muestra en la consola."""
        largo = self.largo_del_pedido(MAXIMO_ENTRAR, "para entrar alcanza con la clave", "")
        cuerpo = self.rfile.read(largo) if largo else b""
        if len(cuerpo) < largo:
            raise Rechazo(400, "Pedido mal armado",
                          "Llegaron %d bytes de los %d que decía Content-Length."
                          % (len(cuerpo), largo))
        valores = [v for n, v in pares_de_consulta(cuerpo.decode("latin-1")) if n == "clave"]
        if len(valores) == 1 and iguales(valores[0], self.server.clave):
            return self.dar_cookie(self.host_es_publico())
        return self.error(403, "Clave incorrecta",
                          "La clave no es correcta. Volvé a /entrar y escribila de nuevo.")


class Servidor(socketserver.TCPServer):
    """Un pedido por vez, sin hilos (A6). No consulta nombres en la red."""
    allow_reuse_address = True
    allow_reuse_port = False

    def handle_error(self, request, client_address):
        e = sys.exc_info()[1]
        try:
            print("Error atendiendo un pedido: %s" % g4(motivo_error(e)),
                  file=sys.stderr, flush=True)
        except (OSError, ValueError):
            pass


# ---------------------------------------------------------------------------
# Arranque
# ---------------------------------------------------------------------------

class Fallo(Exception):
    """Error de arranque: mensaje claro, código 1."""


class Analizador(argparse.ArgumentParser):
    def error(self, message):
        raise Fallo("%s\n%s" % (message, self.format_usage().rstrip()))


def expandir(ruta):
    if ruta == "~" or ruta.startswith("~/"):
        return CASA + ruta[1:]
    return ruta


def bandejas_autorizadas():
    """A3: cada una de las cinco cuenta solo si es una carpeta de verdad en ese lugar exacto."""
    autorizadas = set()
    for nombre in NOMBRES_BANDEJAS:
        ruta = os.path.join(PRACTICA, nombre)
        try:
            info = os.lstat(ruta)
        except OSError:
            continue
        if stat.S_ISDIR(info.st_mode) and os.path.realpath(ruta) == ruta:
            autorizadas.add(ruta)
    return autorizadas


def validar_bandeja(pedida):
    dada = expandir(pedida)
    try:
        real = os.path.realpath(dada)
    except OSError as e:
        raise Fallo("No se pudo resolver la carpeta %s: %s." % (g4(pedida), motivo_error(e)))

    if real in bandejas_autorizadas():
        return real

    candidatas = {os.path.join(PRACTICA, n): n for n in NOMBRES_BANDEJAS}
    lista = "\n".join("  ~/practica/" + n for n in NOMBRES_BANDEJAS)
    explicacion = ("Solo se aceptan estas cinco, y solo si son carpetas de verdad "
                   "(no enlaces) en ese lugar exacto:\n" + lista)

    if not os.path.lexists(dada):
        if real in candidatas:
            raise Fallo("La bandeja %s no existe. El panel no la crea. Para crearla:\n"
                        "  mkdir ~/practica/%s" % (g4(pedida), candidatas[real]))
        raise Fallo("La carpeta %s no existe, y además no es una bandeja permitida.\n%s"
                    % (g4(pedida), explicacion))
    if os.path.islink(dada):
        raise Fallo("%s es un enlace (apunta a %s). Una bandeja no puede ser un enlace.\n%s"
                    % (g4(pedida), g4(real), explicacion))
    if real in candidatas:
        raise Fallo("%s no es una carpeta de verdad en ese lugar exacto.\n%s"
                    % (g4(pedida), explicacion))
    raise Fallo("%s (ruta real: %s) no es una bandeja permitida.\n%s"
                % (g4(pedida), g4(real), explicacion))


def solo_digitos(texto):
    return re.fullmatch(r"[0-9]+", texto) is not None


def arrancar():
    analizador = Analizador(prog="panel.py", allow_abbrev=False,
                            description="Panel web local para ver la bandeja y ORDENAR.")
    analizador.add_argument("--puerto", default=PUERTO_POR_DEFECTO, metavar="N")
    analizador.add_argument("--bandeja", default=BANDEJA_NORMAL, metavar="CARPETA")
    analizador.add_argument("--registros", default=REGISTROS_POR_DEFECTO, metavar="CARPETA")
    analizador.add_argument("--corridas", default=CORRIDAS_POR_DEFECTO, metavar="CARPETA")
    analizador.add_argument("--reserva", default=None, metavar="BYTES")
    analizador.add_argument("--publico", default=None, metavar="NOMBRE")
    args = analizador.parse_args()

    # A2: puerto.
    if not solo_digitos(args.puerto) or not 1024 <= int(args.puerto) <= 65535:
        raise Fallo("El puerto tiene que ser un número de 1024 a 65535 (se dio: %s)."
                    % g4(args.puerto))
    puerto = int(args.puerto)

    # A3: bandeja.
    bandeja = validar_bandeja(args.bandeja)

    # S4: reserva (se usa recién en la etapa 3, pero se valida desde el arranque).
    if args.reserva is not None:
        if bandeja == BANDEJA_NORMAL:
            raise Fallo("--reserva no se puede usar con la bandeja de uso normal: "
                        "ahí la reserva es fija, 20 GiB.")
        if not solo_digitos(args.reserva):
            raise Fallo("--reserva tiene que ser un número entero de bytes, 0 o más "
                        "(se dio: %s)." % g4(args.reserva))
        reserva = int(args.reserva)
    else:
        reserva = RESERVA_FIJA

    # P1: el nombre público, exacto.
    publico = args.publico
    if (publico is not None and publico != NOMBRE_PUBLICO_FIJO
            and NOMBRE_PUBLICO.fullmatch(publico) is None):
        raise Fallo("--publico tiene que ser, sin https:// ni /, exactamente %s, o la "
                    "dirección del túnel rápido que muestra cloudflared: una parte de 1 a "
                    "63 letras minúsculas (a-z), números y guiones, que no empiece ni "
                    "termine con guion, seguida de .trycloudflare.com; por ejemplo, "
                    "abc-def.trycloudflare.com (se dio: %s)."
                    % (NOMBRE_PUBLICO_FIJO, g4(publico)))

    # A4: registros y corridas solo se leen; si no existen, se arranca igual.
    config = {
        "bandeja": bandeja,
        "registros": os.path.abspath(expandir(args.registros)),
        "corridas": os.path.abspath(expandir(args.corridas)),
        "reserva": reserva,
    }

    # A1: solo 127.0.0.1.
    try:
        servidor = Servidor(("127.0.0.1", puerto), Atendedor)
    except OSError as e:
        if e.errno == errno.EADDRINUSE:
            raise Fallo("El puerto %d está ocupado (ya hay otro programa escuchando ahí). "
                        "Probá con otro: --puerto N." % puerto)
        raise Fallo("No se pudo escuchar en 127.0.0.1:%d: %s." % (puerto, motivo_error(e)))

    # A5: clave nueva, al azar, que no se guarda en ningún archivo.
    servidor.clave = secrets.token_urlsafe(32)
    servidor.puerto = puerto
    servidor.config = config
    servidor.publico = publico

    try:
        print("Abrí en el navegador: http://localhost:%d/?entrar=%s" % (puerto, servidor.clave))
        if publico is not None:
            print("Dirección pública (cualquiera ve y descarga): https://%s/" % publico)
            print("Para subir y mover desde internet: abrí https://%s/entrar y escribí la clave"
                  % publico)
        print("Para apagar: Ctrl+C", flush=True)
        servidor.serve_forever()
    finally:
        servidor.server_close()
    return 0


def main():
    try:
        return arrancar()
    except Fallo as e:
        try:
            print("panel.py: %s" % e, file=sys.stderr, flush=True)
        except OSError:
            pass
        return 1
    except KeyboardInterrupt:
        try:
            print("Panel apagado.", flush=True)
        except OSError:
            pass
        return 0


if __name__ == "__main__":
    sys.exit(main())
