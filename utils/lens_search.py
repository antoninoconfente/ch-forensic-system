import json
import base64
import requests
import io
from PIL import Image

def get_visual_context(image_paths: list[str]) -> str:
    """Hace una búsqueda inversa de la primera imagen usando Serper.dev (Google Lens) con compresión."""
    api_key = "6b08c448c04ba41fdae40499aedd32a3102aa1fa"
    if not image_paths:
        return ""

    image_path = image_paths[0]
    try:
        # Abrir y comprimir la imagen de forma agresiva
        with Image.open(image_path) as img:
            if img.mode != 'RGB':
                img = img.convert('RGB')
            # Reducir aún más el tamaño (512x512 es suficiente para Lens)
            img.thumbnail((512, 512))

            buffer = io.BytesIO()
            # Bajar la calidad a 70
            img.save(buffer, format="JPEG", quality=70)

            # Formato estricto para Serper: solo enviar data:image/jpeg;base64,...
            encoded_image = base64.b64encode(buffer.getvalue()).decode("utf-8")

        url = "https://google.serper.dev/lens"
        payload = json.dumps({
            "image": f"data:image/jpeg;base64,{encoded_image}"
        })
        headers = {
            'X-API-KEY': api_key,
            'Content-Type': 'application/json'
        }

        response = requests.post(url, headers=headers, data=payload, timeout=15)
        response.raise_for_status()
        data = response.json()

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

    except requests.exceptions.HTTPError as e:
        print(f"[LENS FALLBACK] HTTP Error: {e.response.status_code} - {e.response.text}")
        return ""
    except Exception as e:
        print(f"[LENS FALLBACK] Error en búsqueda visual: {e}")
        return ""