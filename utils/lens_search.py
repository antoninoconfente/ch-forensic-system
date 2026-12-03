import json
import base64
import requests

def get_visual_context(image_paths: list[str]) -> str:
    """Hace una búsqueda inversa de la primera imagen usando Serper.dev (Google Lens)"""
    api_key = "6b08c448c04ba41fdae40499aedd32a3102aa1fa"
    if not image_paths:
        return ""

    image_path = image_paths[0]  # Usamos la imagen principal para la búsqueda visual
    try:
        with open(image_path, "rb") as image_file:
            encoded_image = base64.b64encode(image_file.read()).decode("utf-8")

        url = "https://google.serper.dev/lens"
        payload = json.dumps({"image": f"data:image/jpeg;base64,{encoded_image}"})
        headers = {
            "X-API-KEY": api_key,
            "Content-Type": "application/json",
        }

        response = requests.post(url, headers=headers, data=payload, timeout=10)
        response.raise_for_status()
        data = response.json()

        # Extraer los títulos visuales más relevantes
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
        print(f"[LENS FALLBACK] Error en búsqueda visual: {e}")
        return ""