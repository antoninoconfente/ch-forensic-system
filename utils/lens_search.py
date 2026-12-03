import json
import requests
import io
import os
import uuid
from PIL import Image
from database.client import supabase

def get_visual_context(image_paths: list[str]) -> str:
    """Sube la imagen a Supabase Storage, genera una URL firmada de 60s y consulta Serper Lens."""
    api_key = os.environ.get("SERPER_API_KEY", "6b08c448c04ba41fdae40499aedd32a3102aa1fa")

    if not image_paths or not supabase:
        return ""

    image_path = image_paths[0]
    temp_object_path = f"lens_temp/lens_{uuid.uuid4().hex[:8]}.jpg"
    bucket_name = os.environ.get("SUPABASE_BUCKET", "evidence")

    try:
        # 1. Comprimir imagen en memoria para subida rápida a Supabase
        with Image.open(image_path) as img:
            if img.mode != 'RGB':
                img = img.convert('RGB')
            img.thumbnail((1024, 1024))
            buffer = io.BytesIO()
            img.save(buffer, format="JPEG", quality=85)
            buffer.seek(0)

        # 2. Subir imagen temporal al bucket de Supabase
        res = supabase.storage.from_(bucket_name).upload(
            temp_object_path,
            buffer.read(),
            file_options={"content-type": "image/jpeg", "upsert": "true"}
        )

        # 3. Generar URL firmada de corta duración (60 segundos)
        signed_url_res = supabase.storage.from_(bucket_name).create_signed_url(
            temp_object_path,
            60  # La URL se autodestruye en 60 segundos
        )
        public_url = signed_url_res.get("signedURL") or signed_url_res.get("signedUrl")

        if not public_url:
            raise ValueError("No se pudo generar la URL firmada de Supabase.")

        # 4. Enviar la URL firmada a Serper Lens
        url = "https://google.serper.dev/lens"
        payload = json.dumps({"url": public_url})
        headers = {
            'X-API-KEY': api_key,
            'Content-Type': 'application/json'
        }

        response = requests.post(url, headers=headers, data=payload, timeout=15)
        response.raise_for_status()
        data = response.json()

        # 5. Borrar la imagen temporal de Supabase inmediatamente para mantener limpio el bucket
        supabase.storage.from_(bucket_name).remove([temp_object_path])

        visual_matches = data.get("visualMatches", [])
        if not visual_matches:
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
        # Intentar limpieza de emergencia en caso de fallo
        try:
            supabase.storage.from_(bucket_name).remove([temp_object_path])
        except:
            pass
        return ""