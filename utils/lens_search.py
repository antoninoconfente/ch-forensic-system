import json
import requests
import io
import os
import uuid
from PIL import Image
from database.client import supabase

def get_visual_context(image_paths: list[str]) -> str:
    """Sube la imagen a Supabase Storage, genera una URL firmada de 60s (absoluta) y consulta Serper Lens."""
    api_key = os.environ.get("SERPER_API_KEY", "6b08c448c04ba41fdae40499aedd32a3102aa1fa")

    if not image_paths or not supabase:
        return ""

    image_path = image_paths[0]
    temp_object_path = f"lens_temp/lens_{uuid.uuid4().hex[:8]}.jpg"
    bucket_name = os.environ.get("SUPABASE_BUCKET", "evidence")
    supabase_url = os.environ.get("SUPABASE_URL", "")

    try:
        # 1. Comprimir imagen en memoria para subida rápida
        with Image.open(image_path) as img:
            if img.mode != 'RGB':
                img = img.convert('RGB')
            img.thumbnail((1024, 1024))
            buffer = io.BytesIO()
            img.save(buffer, format="JPEG", quality=85)
            buffer.seek(0)

        # 2. Subir imagen temporal
        res = supabase.storage.from_(bucket_name).upload(
            temp_object_path,
            buffer.read(),
            file_options={"content-type": "image/jpeg", "upsert": "true"}
        )

        # 3. Generar URL firmada de corta duración
        signed_url_res = supabase.storage.from_(bucket_name).create_signed_url(
            temp_object_path,
            60
        )

        # Obtener el string de la URL (intentar varias claves comunes del SDK)
        raw_url = signed_url_res.get("signedURL") or signed_url_res.get("signedUrl") or signed_url_res.get("signed_url")

        if not raw_url:
            raise ValueError(f"No se encontró la URL firmada en la respuesta: {signed_url_res}")

        # 3.5 [CRÍTICO] Forzar URL absoluta si es relativa
        if raw_url.startswith("/"):
            if not supabase_url:
                raise ValueError("Falta SUPABASE_URL en el entorno para completar el path relativo.")
            public_url = f"{supabase_url.rstrip('/')}{raw_url}"
        else:
            public_url = raw_url

        print(f"[VISIÓN TRACE] URL pública generada para Lens: {public_url}")

        # 4. Enviar a Serper Lens
        url = "https://google.serper.dev/lens"
        payload = json.dumps({"url": public_url})
        headers = {
            'X-API-KEY': api_key,
            'Content-Type': 'application/json'
        }

        response = requests.post(url, headers=headers, data=payload, timeout=15)
        response.raise_for_status()
        data = response.json()

        # 5. Limpieza
        supabase.storage.from_(bucket_name).remove([temp_object_path])

        visual_matches = data.get("visualMatches", [])
        if not visual_matches:
            print("[VISIÓN TRACE] Lens devolvió 200 pero 0 visualMatches.")
            return ""

        top_matches = [match.get("title") for match in visual_matches[:5] if match.get("title")]

        context_block = (
            "\n[CONTEXTO VISUAL AUTOMÁTICO (BÚSQUEDA INVERSA)]\n"
            "Los registros fotográficos coinciden en bases de datos externas con las siguientes descripciones:\n"
            f"- {', '.join(top_matches)}\n"
            "Utiliza estas coincidencias para identificar la marca, modelo o autor exacto si no son visibles a simple vista en la pieza.\n"
        )
        return context_block

    except Exception as e:
        print(f"[LENS FALLBACK] Error en búsqueda visual vía Supabase: {e}")
        try:
            supabase.storage.from_(bucket_name).remove([temp_object_path])
        except:
            pass
        return ""