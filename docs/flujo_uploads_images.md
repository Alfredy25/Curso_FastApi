# Flujo de fotos en cola

Todas las rutas exigen JWT. El `id` numérico sale de `FAKE_USERS` según el email del token.

## Estados

```mermaid
stateDiagram-v2
    [*] --> PENDIENTE: POST /upload/uploadfiles/
    PENDIENTE --> EN_PROCESO: POST /api/fotos/{id}/bloquear
    EN_PROCESO --> EN_PROCESO: POST /api/fotos/{id}/heartbeat
    EN_PROCESO --> PENDIENTE: POST /api/fotos/{id}/desbloquear
    EN_PROCESO --> PENDIENTE: lock vencido y otro usuario bloquea
    EN_PROCESO --> COMPLETADO: POST /api/fotos/{id}/completar
    EN_PROCESO --> DESCARTADO: POST /api/fotos/{id}/descartar
    COMPLETADO --> [*]
    DESCARTADO --> [*]
```

`PENDIENTE` y `EN_PROCESO` salen en `GET /api/fotos`. `COMPLETADO` y `DESCARTADO` se quedan en la base y ya no aparecen en ese listado. Al cerrar se borran el original y la miniatura.

El lock dura 5 minutos desde `locked_at`. Si venció, otro usuario puede bloquear la foto. Los archivos siguen en disco.

## Qué ve cada PC

```mermaid
flowchart TD
    poll["GET /api/fotos"] --> json["JSON: id, filename, status, lock, thumb_url"]
    json --> nuevo{id nuevo en la cola local}
    nuevo -->|si| thumb["GET /api/fotos/{id}/thumb"]
    nuevo -->|no| espera[esperar el siguiente poll]
    thumb --> pintar[pintar la miniatura]
    pintar --> abrir{el usuario abre la foto}
    abrir --> lock["POST /api/fotos/{id}/bloquear"]
    lock -->|200| archivo["GET /api/fotos/{id}/archivo"]
    lock -->|409| ocupada[otro usuario la tiene viva]
    archivo --> trabajo[OCR en el escritorio]
    trabajo --> fin{que hace}
    fin -->|guardar| completar["POST /api/fotos/{id}/completar"]
    fin -->|soltar| soltar["POST /api/fotos/{id}/desbloquear"]
    fin -->|tirar| tirar["POST /api/fotos/{id}/descartar"]
    fin -->|sigue mas de 5 min| beat["POST /api/fotos/{id}/heartbeat"]
```

Ver la miniatura no bloquea la fila. El original solo lo recibe quien tiene el lock vigente.

## Subida

`POST /upload/uploadfiles/` procesa el lote archivo por archivo. Uno malo no cancela a los demás.

```mermaid
flowchart TD
    inicio[archivo del lote] --> nombre{filename ya esta PENDIENTE o EN_PROCESO}
    nombre -->|si| skipped[result skipped]
    nombre -->|no| mime{MIME png o jpeg}
    mime -->|no| errorMime[result error]
    mime -->|si| pil{Pillow verify}
    pil -->|no| errorImg[result error]
    pil -->|si| disco[guardar original con uuid]
    disco --> peso{supera el tope MB}
    peso -->|si| errorPeso[borra el original y result error]
    peso -->|no| mini[thumb JPEG lado largo 88 px calidad 70]
    mini --> insert{insert en sobres_fotos}
    insert -->|ok| created[result created status PENDIENTE]
    insert -->|nombre duplicado| skipped2[borra archivos y result skipped]
```

El mismo `filename` puede volver a subirse cuando la fila anterior ya está `COMPLETADO` o `DESCARTADO`.

## Bloquear

```mermaid
flowchart TD
    pedir["POST /api/fotos/{id}/bloquear"] --> existe{existe la fila}
    existe -->|no| e404[404]
    existe -->|si| estado{status}
    estado -->|COMPLETADO o DESCARTADO| e409cola[409 ya no esta en la cola]
    estado -->|PENDIENTE| ok[200 EN_PROCESO locked_at ahora]
    estado -->|EN_PROCESO y soy yo| ok
    estado -->|EN_PROCESO y locked_at tiene mas de 5 min| ok
    estado -->|EN_PROCESO y el lock de otro sigue vivo| e409[409]
```

`desbloquear` solo lo hace el dueño: vuelve a `PENDIENTE` y no borra archivos. `completar` y `descartar` exigen lock vigente del mismo usuario. `completar` puede recibir `registro_id`.
