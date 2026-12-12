import json
import requests
import io
import os
import uuid
import time
from PIL import Image, ImageChops
from database.client import log_finops_metric, supabase

def _lens_match_record(match: dict) -> dict | None:
    title = str(match.get("title") or "").strip()
    url = str(match.get("link") or "").strip()
    if not title and not url:
        return None
    price = match.get("price")
    if isinstance(price, dict):
        price_raw = str(price.get("value") or price.get("extracted_value") or "").strip()
        currency = str(price.get("currency") or "").strip()
    else:
        price_raw = str(price or "").strip()
        currency = ""
    return {
        "title": title,
        "url": url,
        "source": str(match.get("source") or "Google Lens").strip(),
        "price_raw": price_raw,
        "currency": currency,
        "thumbnail": str(match.get("thumbnail") or "").strip(),
    }


def get_visual_context_and_matches(
    image_paths: list[str],
    *,
    case_id: str | None = None,
    user_email: str | None = None,
    max_matches: int = 8,
) -> tuple[str, list[dict]]:
    """Misma consulta Google Lens, con el bloque de texto forense y las fichas estructuradas."""
    # Nueva API Key de SerpApi inyectada directamente
    api_key = "dc551cfa513bb6d364a342fa1baea27f78067a02c860535eaff469e0e6519df2"
    
    if not image_paths or not supabase:
        return "", []
        
    image_path = image_paths[0]
    temp_object_path = f"lens_temp/lens_{uuid.uuid4().hex[:8]}.jpg"
    bucket_name = os.environ.get("SUPABASE_BUCKET", "evidence")
    supabase_url = os.environ.get("SUPABASE_URL", "")
    
    try:
        # 1. Preparar imagen (Auto-Crop y Compresión suave)
        with Image.open(image_path) as img:
            if img.mode != 'RGB':
                img = img.convert('RGB')
                
            # Auto-Crop: recorta bordes blancos/sólidos para que Lens se centre en el objeto
            bg = Image.new(img.mode, img.size, img.getpixel((0,0)))
            diff = ImageChops.difference(img, bg)
            diff = ImageChops.add(diff, diff, 2.0, -100)
            bbox = diff.getbbox()
            if bbox:
                img = img.crop(bbox)
                
            # Calidad óptima para SerpApi (max 1024px)
            img.thumbnail((1024, 1024), Image.Resampling.LANCZOS)
            buffer = io.BytesIO()
            img.save(buffer, format="JPEG", quality=90)
            buffer.seek(0)
            
        # 2. Subir a Supabase
        res = supabase.storage.from_(bucket_name).upload(
            temp_object_path, 
            buffer.read(), 
            file_options={"content-type": "image/jpeg", "upsert": "true"}
        )
        
        # 3. Generar URL firmada
        signed_url_res = supabase.storage.from_(bucket_name).create_signed_url(temp_object_path, 60)
        raw_url = signed_url_res.get("signedURL") or signed_url_res.get("signedUrl") or signed_url_res.get("signed_url")
        
        if not raw_url:
            raise ValueError(f"No URL en respuesta: {signed_url_res}")
            
        if raw_url.startswith("/"):
            if not supabase_url:
                raise ValueError("Falta SUPABASE_URL para completar path relativo.")
            public_url = f"{supabase_url.rstrip('/')}{raw_url}"
        else:
            public_url = raw_url
            
        print(f"[VISIÓN TRACE] URL SerpApi Lens (1024px, quality=90): {public_url}")
            
        # 4. Enviar a SerpApi (Engine: google_lens)
        endpoint = "https://serpapi.com/search"
        params = {
            "engine": "google_lens",
            "url": public_url,
            "api_key": api_key
        }
        
        t0 = time.perf_counter()
        response = requests.get(endpoint, params=params, timeout=20)
        response.raise_for_status()
        log_finops_metric(
            agent_name="Forense",
            provider="serpapi",
            operation_type="visual_lens",
            credits_used=1,
            execution_time_ms=int((time.perf_counter() - t0) * 1000),
            case_id=case_id,
            user_email=user_email,
        )
        data = response.json()
        
        # 5. Limpieza con Retraso Crítico
        # Damos 2 segundos para asegurar que los workers de SerpApi descargaron la imagen.
        time.sleep(2)
        try:
            supabase.storage.from_(bucket_name).remove([temp_object_path])
        except Exception as e:
            print(f"[VISIÓN TRACE] Advertencia al borrar caché de Lens: {e}")
        
        # Extraer coincidencias visuales del JSON de SerpApi
        visual_matches = data.get("visual_matches", [])
        if not visual_matches:
            print("[VISIÓN TRACE] SerpApi devolvió 200 pero 0 visual_matches.")
            return "", []
            
        top_matches = [match.get("title") for match in visual_matches[:5] if match.get("title")]
        structured_matches = []
        for match in visual_matches[:max_matches]:
            if not isinstance(match, dict):
                continue
            record = _lens_match_record(match)
            if record:
                structured_matches.append(record)
        
        context_block = (
            "\n[CONTEXTO VISUAL AUTOMÁTICO (BÚSQUEDA INVERSA - SERPAPI)]\n"
            "Los registros fotográficos coinciden en bases de datos externas con las siguientes descripciones:\n"
            f"- {', '.join(top_matches)}\n"
            "Utiliza estas coincidencias para identificar la marca, modelo o autor exacto si no son visibles a simple vista en la pieza.\n"
        )
        return context_block, structured_matches
        
    except Exception as e:
        print(f"[LENS FALLBACK] Error con SerpApi: {e}")
        return "", []


def get_visual_context(
    image_paths: list[str],
    *,
    case_id: str | None = None,
    user_email: str | None = None,
) -> str:
    """Sube la imagen a Supabase Storage con Auto-Crop, genera una URL absoluta y consulta SerpApi (Google Lens)."""
    context_block, _matches = get_visual_context_and_matches(
        image_paths,
        case_id=case_id,
        user_email=user_email,
    )
    return context_block