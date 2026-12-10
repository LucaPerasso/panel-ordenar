#!/usr/bin/env python3
"""registrar.py: lanzador de ~/practica/ordenar.py que guarda un registro de cada corrida.

Uso:
    python3 ~/panel/registrar.py <los mismos argumentos que ordenar.py>

Solo biblioteca estándar (Python 3.12).
"""

import datetime
import errno
import json
import os
import pwd
import subprocess
import sys

# La carpeta personal se toma de la base de usuarios, no de $HOME.
CASA = pwd.getpwuid(os.getuid()).pw_dir
ORDENAR = os.path.join(CASA, "practica", "ordenar.py")
CARPETA_REGISTROS = os.path.join(CASA, "registros_ordenar")
INTENTOS_NOMBRE = 5


def g4(valor):
    """Regla G4: texto apto para mostrar en una sola línea."""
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
        elif 0xDC80 <= o <= 0xDCFF:
            partes.append("\\x%02x" % (o - 0xDC00))
        elif 0xD800 <= o <= 0xDFFF:
            partes.append("\\u%04x" % o)
        else:
            partes.append(c)
    return "".join(partes)


def avisar(mensaje):
    try:
        print(mensaje, file=sys.stderr, flush=True)
    except OSError:
        pass


def escribir_todo(flujo, datos):
    """Escribe bytes crudos en stdout/stderr; si la salida está cerrada, no falla."""
    try:
        flujo.buffer.write(datos)
        flujo.buffer.flush()
    except BrokenPipeError:
        # Que Python no se queje al cerrar.
        try:
            nulo = os.open(os.devnull, os.O_WRONLY)
            os.dup2(nulo, flujo.fileno())
        except OSError:
            pass
    except OSError:
        pass


def correr(argumentos):
    """Corre ordenar.py sin shell. Devuelve (código, salida, errores) en bytes."""
    proceso = subprocess.Popen(
        [sys.executable or "python3", ORDENAR, *argumentos],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        salida, errores = proceso.communicate()
    except KeyboardInterrupt:
        # ordenar.py también recibió el Ctrl+C: se junta lo que haya impreso.
        try:
            salida, errores = proceso.communicate(timeout=10)
        except (KeyboardInterrupt, subprocess.TimeoutExpired):
            proceso.kill()
            salida, errores = proceso.communicate()
    return proceso.returncode, salida, errores


def codigo_de_salida(codigo):
    """Si ordenar.py murió por una señal (código negativo), se usa 128 + señal, como el shell."""
    if codigo < 0:
        return 128 + (-codigo)
    return codigo


def carpeta_actual():
    try:
        return os.getcwd()
    except OSError as e:
        return "(no se pudo saber la carpeta actual: %s)" % (e.strerror or e)


def guardar_registro(registro, momento):
    """Guarda el registro en modo exclusivo. Devuelve None si salió bien, o el motivo."""
    try:
        os.mkdir(CARPETA_REGISTROS, 0o700)
    except FileExistsError:
        pass
    except OSError as e:
        return "no se pudo crear la carpeta %s: %s" % (g4(CARPETA_REGISTROS), e.strerror or e)

    try:
        dir_fd = os.open(CARPETA_REGISTROS,
                         os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as e:
        if e.errno in (errno.ELOOP, errno.ENOTDIR):
            return "%s no es una carpeta de verdad (es un enlace o un archivo)" % g4(CARPETA_REGISTROS)
        return "no se pudo abrir la carpeta %s: %s" % (g4(CARPETA_REGISTROS), e.strerror or e)

    datos = (json.dumps(registro, ensure_ascii=True, indent=2) + "\n").encode("ascii")
    try:
        for intento in range(INTENTOS_NOMBRE):
            if intento:
                momento = datetime.datetime.now()
            nombre = momento.strftime("%Y%m%d_%H%M%S_%f") + ".json"
            try:
                fd = os.open(nombre,
                             os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                             0o600, dir_fd=dir_fd)
            except FileExistsError:
                continue  # nunca se pisa: se prueba con otro momento
            except OSError as e:
                return "no se pudo crear %s: %s" % (g4(nombre), e.strerror or e)
            try:
                vista = memoryview(datos)
                while vista:
                    escritos = os.write(fd, vista)
                    vista = vista[escritos:]
            except OSError as e:
                return "no se pudo escribir %s (puede haber quedado incompleto): %s" % (
                    g4(nombre), e.strerror or e)
            finally:
                os.close(fd)
            return None
        return "ya existían registros con ese nombre (%d intentos)" % INTENTOS_NOMBRE
    finally:
        os.close(dir_fd)


def principal():
    argumentos = sys.argv[1:]

    if not os.path.lexists(ORDENAR):
        avisar("registrar.py: no existe %s, así que no hay nada para correr. "
               "No se guardó ningún registro." % g4(ORDENAR))
        return 1

    inicio = datetime.datetime.now().astimezone()
    carpeta = carpeta_actual()

    try:
        codigo, salida, errores = correr(argumentos)
    except OSError as e:
        avisar("registrar.py: no se pudo correr ordenar.py: %s. "
               "No se guardó ningún registro." % g4(str(e.strerror or e)))
        return 1

    escribir_todo(sys.stdout, salida)
    escribir_todo(sys.stderr, errores)

    registro = {
        "fecha": inicio.isoformat(),
        "argumentos": argumentos,
        "carpeta_actual": carpeta,
        "codigo": codigo,
        "salida": salida.decode("utf-8", "backslashreplace"),
        "errores": errores.decode("utf-8", "backslashreplace"),
    }
    motivo = guardar_registro(registro, inicio.replace(tzinfo=None))
    if motivo is not None:
        avisar("registrar.py: no se guardó el registro de esta corrida: %s" % motivo)

    return codigo_de_salida(codigo)


def main():
    try:
        return principal()
    except KeyboardInterrupt:
        avisar("registrar.py: interrumpido con Ctrl+C.")
        return 130


if __name__ == "__main__":
    sys.exit(main())
