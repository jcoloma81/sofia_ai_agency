import os
import sys
import re
import time
import json
import base64
import argparse
import urllib.parse
import unicodedata
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor
import requests
from bs4 import BeautifulSoup
import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter

# Ensure parent directory is in sys.path
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PARENT_DIR = os.path.dirname(BASE_DIR)
if PARENT_DIR not in sys.path:
    sys.path.insert(0, PARENT_DIR)

try:
    from app.database import SessionLocal
    from app.models.prospect import Prospect
except Exception as e:
    SessionLocal = None
    Prospect = None

EMAIL_REGEX = re.compile(r'[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}')
PHONE_REGEX = re.compile(r'(?:\+?54\s?)?(?:9\s?)?(?:\d{2,4}\s?[-.\s]?\d{3,4}[-.\s]?\d{3,4})')

HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36',
    'Accept-Language': 'es-419,es;q=0.9,en;q=0.8'
}

DIRECTORY_DOMAINS = [
    'google.com', 'wikipedia.org', 'maps.google', 'yelp.com',
    'cylex', 'mercadolibre', 'tripadvisor', 'booking.com', 'foursquare.com',
    'guia-local', 'habitissimo', 'linkedin.com', 'twitter.com', 'youtube.com',
    'pinterest.com', 'github.com', 'wordpress.com', 'wixsite.com', 'facebook.com',
    'instagram.com', 'x.com', 'clarin.com', 'infobae.com', 'pagina12.com.ar',
    'cronista.com', 'lanacion.com.ar', 'todosnegocios',
    'doctoralia', 'doctoraliar', 'paginasamarillas', 'cuitonline', 'dateas',
    'telexplorer', 'argentino.com.ar', 'guiaargentina', 'turnosweb',
    'drapp.com.ar', 'wiri.salud', 'pami.org.ar', 'osde.com.ar',
    'swissmedical.com.ar', '.gob.ar', '.gov.ar',
    'centropediatrica.com.ar', 'centrosdesalud.com.ar', 'turnosmedicos',
    'guiadelasalud', 'saludpublica', 'buscarmedico', 'clinicassalud',
    'infoguia', 'paginasblancas', 'guiamedica', 'medicosargentina',
    'mercadopago', 'linktr.ee', 'tiktok.com', 'wa.me'
]

# Area codes for key Argentine cities
CITY_AREA_CODES = {
    'parana': '343',
    'paraná': '343',
    'santa fe': '342',
    'rosario': '341',
    'rafaela': '3492',
    'venado tuerto': '3462',
    'cordoba': '351',
    'córdoba': '351',
    'rio cuarto': '358',
    'río cuarto': '358',
    'villa carlos paz': '3541',
    'buenos aires': '11',
    'caba': '11',
    'la plata': '221',
    'mar del plata': '223',
    'bahia blanca': '291',
    'bahía blanca': '291',
    'tandil': '249',
    'concepcion del uruguay': '3442',
    'concepción del uruguay': '3442',
    'colon': '3447',
    'colón': '3447',
    'concordia': '345',
    'gualeguaychu': '3446',
    'gualeguaychú': '3446',
    'mendoza': '261',
    'neuquen': '299',
    'neuquén': '299',
    'tucuman': '381',
    'tucumán': '381',
    'salta': '387'
}

CITY_PROVINCES = {
    'parana': 'Entre Rios',
    'concordia': 'Entre Rios',
    'gualeguaychu': 'Entre Rios',
    'concepcion del uruguay': 'Entre Rios',
    'colon': 'Entre Rios',
    'santa fe': 'Santa Fe',
    'rosario': 'Santa Fe',
    'rafaela': 'Santa Fe',
    'venado tuerto': 'Santa Fe',
    'cordoba': 'Cordoba',
    'rio cuarto': 'Cordoba',
    'villa carlos paz': 'Cordoba',
    'la plata': 'Buenos Aires',
    'mar del plata': 'Buenos Aires',
    'bahia blanca': 'Buenos Aires',
    'tandil': 'Buenos Aires',
    'buenos aires': 'Buenos Aires',
    'caba': 'Buenos Aires',
    'mendoza': 'Mendoza',
    'neuquen': 'Neuquen',
    'tucuman': 'Tucuman',
    'salta': 'Salta'
}

def remove_accents(input_str):
    if not input_str:
        return ''
    nfkd_form = unicodedata.normalize('NFKD', str(input_str))
    return "".join([c for c in nfkd_form if not unicodedata.combining(c)])

def clean_phone_number(phone_raw, city="Paraná"):
    """
    Normalizes Argentine phone numbers to E.164 international format:
    e.g. 5493434074434, 5493424690429.
    """
    if not phone_raw:
        return None
    digits = re.sub(r'[^\d]', '', str(phone_raw))
    if len(digits) < 7:
        return None
    
    # Strip leading zeros
    digits = re.sub(r'^0+', '', digits)
    # Reject Argentine toll-free numbers (0800 / 0810)
    if digits.startswith(('800', '810', '54800', '54810', '549800', '549810')):
        return None
    
    city_norm = remove_accents(city).lower().strip()
    default_ac = CITY_AREA_CODES.get(city_norm, '343')
    
    # Fix malformed 540... (e.g. +54 0343 ...)
    if digits.startswith('540'):
        digits = '54' + digits[3:]
    
    # Check if already starts with 54 (Argentina)
    if digits.startswith('54'):
        if not digits.startswith('549'):
            if len(digits) == 12: # e.g. 54 343 4567890
                digits = '549' + digits[2:]
        return digits if len(digits) in (12, 13) else None

    # Handle mobile prefix '15' right at start (e.g. 155312953 without area code)
    if digits.startswith('15') and len(digits) == 9:
        digits = default_ac + digits[2:]

    # Handle removal of '15' mobile prefix after known area code:
    for ac in ['343', '342', '341', '11', '351', '3442', '3447', '345', '3446']:
        if digits.startswith(ac + '15') and len(digits) >= len(ac) + 2 + 6:
            digits = ac + digits[len(ac)+2:]
            break
            
    if len(digits) == 10: # e.g. 3434567890 (area code + number)
        digits = '549' + digits
    elif len(digits) == 8 and digits.startswith(('4', '5', '6', '7')):
        # Local landline in Paraná without area code
        digits = '549' + default_ac + digits
    elif len(digits) == 7:
        # Local 7-digit landline without area code
        digits = '549' + default_ac + digits
    elif not digits.startswith('549') and len(digits) >= 10:
        digits = '549' + digits
        
    return digits if len(digits) in (12, 13) else None

def clean_email_address(email_raw):
    if not email_raw:
        return None
    email = email_raw.lower().strip()
    email = re.sub(r'[.,;:\'\"()\[\]{}]+$', '', email)
    if not EMAIL_REGEX.fullmatch(email):
        return None
    
    if any(email.endswith(ext) for ext in ['.png', '.jpg', '.jpeg', '.gif', '.svg', '.webp', '.css', '.js', '.mp4', '.pdf']):
        return None
    if any(bad in email for bad in [
        'email@email.com', 'correo@correo.com', 'example@', 'sentry.io', 'wix.com',
        'domain.com', 'yourname@', 'u003e', 'username@', 'test@', 'tu@email.com',
        'tunombre@', 'su@email.com', 'nombre@ejemplo', 'perez@dominio', 'easy.contacto',
        'noreply@', 'no-reply@', 'webmaster@', 'privacy@', 'privacidad@', 'doctoralia',
        'john@doe', 'jane@doe', 'rrhh@', 'seleccion@', 'prensa@', 'empleo@',
        'postulaciones@', 'recursoshumanos@', 'cv@'
    ]):
        return None
    return email

def classify_rubro(name, query_rubro="comercio", campaign="actualizador_pro"):
    n = remove_accents(name).lower()
    if campaign == "sofia_clinicas":
        if any(k in n for k in ['odont', 'dental', 'ortodoncia', 'implante']):
            return 'Clínica / Consultorio Odontológico'
        elif any(k in n for k in ['oftalm', 'ojos', 'vision', 'ocular']):
            return 'Centro Oftalmológico'
        elif any(k in n for k in ['kinesiolog', 'fisioterap', 'rehabilitac']):
            return 'Kinesiología & Rehabilitación'
        elif any(k in n for k in ['diagnostico', 'imagenes', 'radiolog', 'ecograf', 'laboratorio', 'analisis']):
            return 'Diagnóstico por Imágenes / Laboratorio'
        elif any(k in n for k in ['policonsultorio', 'consultorios']):
            return 'Policonsultorio'
        elif any(k in n for k in ['sanatorio', 'clinica', 'instituto medico', 'centro medico']):
            return 'Centro Médico / Clínica'
        elif any(k in n for k in ['cardio', 'pediatr', 'gineco', 'trauma', 'dermato', 'estetica medica', 'medico', 'salud']):
            return 'Consultorio Especialidades Médicas'
        else:
            return query_rubro.capitalize() if query_rubro else 'Centro Médico / Consultorio'

    if any(k in n for k in ['ferreter', 'bulon', 'tornill', 'herramient', 'buloneria', 'bulonera']):
        return 'Ferretería & Bulonera'
    elif any(k in n for k in ['repuesto', 'motor', 'freno', 'embrague', 'taller', 'lubricentro', 'auto part', 'neumat', 'suspens']):
        return 'Repuestos Automotor / Motos'
    elif any(k in n for k in ['distribuidora', 'mayorista', 'distribuidor', 'al por mayor', 'abasto']):
        return 'Distribuidora & Mayorista'
    elif any(k in n for k in ['supermercado', 'autoservicio', 'almacen', 'minimercado', 'comestibles', 'chango']):
        return 'Supermercado & Autoservicio'
    elif any(k in n for k in ['corralon', 'corralón', 'materiales', 'arena', 'ladrill', 'cement']):
        return 'Corralón & Materiales'
    elif any(k in n for k in ['pinturer', 'pintura', 'revestimient']):
        return 'Pinturería'
    elif any(k in n for k in ['sanitario', 'plomer', 'gas', 'grifer']):
        return 'Sanitarios & Plomería'
    elif any(k in n for k in ['electric', 'iluminac', 'cables', 'led']):
        return 'Electricidad & Iluminación'
    elif any(k in n for k in ['bazar', 'plastico', 'limpieza', 'quimic']):
        return 'Bazar & Limpieza Mayorista'
    else:
        return query_rubro.capitalize() if query_rubro else 'Comercio Minorista / Mayorista'

def is_excluded_clinic_lead(name, website=""):
    n = remove_accents(name).lower().strip()
    w = (website or "").lower()
    if len(n) < 4 or n in ('inicio', 'home', 'centro', 'clinica', 'consultorio', 'portal paciente', 'turnos', 'contacto'):
        return True
    if any(bad in w for bad in ['.gob.ar', '.gov.ar', '.edu.ar', 'doctoralia', 'pami.org.ar', 'voegol', 'aerolineas']):
        return True
    if any(bad in n for bad in [
        'hospital publico', 'hospital municipal', 'hospital provincial',
        'hospital san martin', 'hospital materno infantil', 'hospital san roque',
        'hospital de la avanzada', 'hospital escuela', 'hospital de ninos',
        'hospital domagk', 'hospital pascual palma', 'hospital roballos',
        'hospital de la baxada', 'hospital gerardo',
        'ministerio de salud', 'centro de salud ', 'atencion primaria',
        'salita municipal', 'caps ', 'obra social', 'farmacia ', 'onativia',
        'iosper', 'pami', 'osde', 'sancor salud', 'swiss medical', 'galeno', 'medife',
        'gol linhas', 'aerolineas', 'municipalidad', 'universidad', 'facultad',
        'colegio de ', 'asociacion medica', 'circulo medico', 'federacion medica'
    ]):
        return True
    return False

# Exact urban bounding boxes (south, west, north, east) for Overpass OSM queries
CITY_BBOXES = {
    'parana': (-31.805, -60.585, -31.690, -60.455),
    'santa fe': (-31.685, -60.755, -31.565, -60.640),
    'rosario': (-33.035, -60.755, -32.865, -60.610),
    'concordia': (-31.430, -58.075, -31.345, -57.995),
    'gualeguaychu': (-33.045, -58.555, -32.975, -58.485),
    'concepcion del uruguay': (-32.515, -58.285, -32.450, -58.210),
}

def get_overpass_clinic_leads(city="Paraná"):
    """Queries OpenStreetMap Overpass API inside the exact urban bbox of the city for all health centers."""
    city_norm = remove_accents(city).lower().strip()
    bbox = CITY_BBOXES.get(city_norm)
    if not bbox:
        return []
    s_lat, w_lon, n_lat, e_lon = bbox
    overpass_ql = f"""
    [out:json][timeout:25];
    (
      node["amenity"~"^(clinic|doctors|dentist)$"]({s_lat},{w_lon},{n_lat},{e_lon});
      way["amenity"~"^(clinic|doctors|dentist)$"]({s_lat},{w_lon},{n_lat},{e_lon});
      node["healthcare"~"^(clinic|doctor|dentist|physiotherapist|laboratory|optometrist|centre|rehabilitation|podiatrist|psychotherapist|audiologist|speech_therapist|diagnostic)$"]({s_lat},{w_lon},{n_lat},{e_lon});
      way["healthcare"~"^(clinic|doctor|dentist|physiotherapist|laboratory|optometrist|centre|rehabilitation|podiatrist|psychotherapist|audiologist|speech_therapist|diagnostic)$"]({s_lat},{w_lon},{n_lat},{e_lon});
    );
    out tags center;
    """
    endpoints = [
        "https://overpass-api.de/api/interpreter",
        "https://overpass.kumi.systems/api/interpreter",
    ]
    leads = []
    for ep in endpoints:
        try:
            r = requests.post(ep, data={"data": overpass_ql}, headers={'User-Agent': 'SofiaProspector/2.1 (colomajavier@gmail.com)'}, timeout=28)
            if r.status_code == 200:
                data = r.json()
                for el in data.get("elements", []):
                    tags = el.get("tags") or {}
                    raw_name = (tags.get("name") or "").strip()
                    if not raw_name or len(raw_name) < 3:
                        continue
                    raw_phone = (
                        tags.get("phone")
                        or tags.get("contact:phone")
                        or tags.get("contact:mobile")
                        or tags.get("contact:whatsapp")
                    )
                    raw_email = tags.get("email") or tags.get("contact:email")
                    raw_web = tags.get("website") or tags.get("contact:website") or ""
                    if raw_web and not raw_web.startswith("http"):
                        raw_web = "https://" + raw_web.lstrip("/")
                    street = tags.get("addr:street", "")
                    num = tags.get("addr:housenumber", "")
                    address = f"{street} {num}".strip() or f"{city}, Argentina"
                    hc_tag = tags.get("healthcare:speciality") or tags.get("healthcare") or tags.get("amenity") or "centro medico"
                    leads.append({
                        'name': raw_name,
                        'city': city,
                        'query_rubro': hc_tag,
                        'raw_phone': raw_phone,
                        'raw_email': raw_email,
                        'website': raw_web,
                        'address': address,
                        'snippet': f"{raw_name} {address} {city}",
                        'source': 'Overpass OSM'
                    })
                return leads
        except Exception as e:
            print(f"⚠️ Overpass ({ep}) falló: {e}")
    return leads

def verify_lead_city(seed, valid_phone, valid_email, web_text_norm, target_city):
    """Strictly validates that a lead actually belongs to target_city (prevents off-city bleed)."""
    source = seed.get('source', '')
    if source == 'Overpass OSM':
        return True

    city_norm = remove_accents(target_city).lower().strip()
    prov_norm = remove_accents(CITY_PROVINCES.get(city_norm, '')).lower().strip()
    target_ac = CITY_AREA_CODES.get(city_norm)

    # Reject if lead name or email domain explicitly names ANOTHER city/province and NOT target_city
    name_web_em = remove_accents(f"{seed.get('name', '')} {seed.get('website', '')} {valid_email or ''}").lower()
    other_cities = [c for c in CITY_PROVINCES.keys() if c != city_norm and len(c) >= 5]
    if city_norm not in name_web_em:
        if any(oc in name_web_em for oc in other_cities):
            return False

    # Check if phone belongs to a DIFFERENT known Argentine area code
    if valid_phone and target_ac:
        if valid_phone.startswith(f"549{target_ac}"):
            phone_matches_city = True
        else:
            other_acs = set(CITY_AREA_CODES.values()) - {target_ac}
            if any(valid_phone.startswith(f"549{oac}") for oac in other_acs):
                return False
            phone_matches_city = False
    else:
        phone_matches_city = False

    if source == 'Nominatim OSM':
        addr_norm = remove_accents(seed.get('osm_city_check', '') or seed.get('address', '')).lower()
        return (city_norm in addr_norm) or phone_matches_city

    # For Web Search (DuckDuckGo / Bing): require positive city evidence
    combined = remove_accents(
        f"{seed.get('name', '')} {seed.get('snippet', '')} {seed.get('website', '')} {valid_email or ''} {web_text_norm or ''}"
    ).lower()

    if phone_matches_city and (city_norm in combined or (prov_norm and prov_norm in combined)):
        return True

    # Must mention target city explicitly AND either province or area code or local postal code (3100 for Paraná)
    if city_norm in combined:
        if prov_norm and prov_norm in combined:
            return True
        if target_ac and re.search(rf'\b0?{target_ac}\b', combined):
            return True
        if city_norm == 'parana' and ('3100' in combined or 'entre rios' in combined):
            return True
    return False

# -------------------------------------------------------------
# SOURCE 1: OpenStreetMap / Nominatim Geolocated API
# -------------------------------------------------------------
def get_nominatim_leads(rubro_query, city="Paraná"):
    city_clean = remove_accents(city)
    q = f"{rubro_query} {city_clean} Argentina"
    url = f"https://nominatim.openstreetmap.org/search?q={urllib.parse.quote(q)}&format=json&addressdetails=1&extratags=1&limit=50"
    
    headers = {'User-Agent': 'SofiaActualizadorProspector/2.0 (colomajavier@gmail.com)'}
    leads = []
    
    try:
        r = requests.get(url, headers=headers, timeout=8)
        if r.status_code == 200:
            for it in r.json():
                if not isinstance(it, dict):
                    continue
                display_name = it.get('display_name', '')
                raw_name = display_name.split(',')[0].strip()
                if not raw_name or len(raw_name) < 3:
                    continue
                
                tags = it.get('extratags') or {}
                addr_info = it.get('address') or {}
                osm_locality = addr_info.get('city') or addr_info.get('town') or addr_info.get('village') or addr_info.get('municipality') or ''
                
                # Check phones
                raw_phone = tags.get('phone') or tags.get('contact:phone') or tags.get('contact:mobile')
                raw_email = tags.get('email') or tags.get('contact:email')
                raw_web = tags.get('website') or tags.get('contact:website')
                
                street = addr_info.get('road', '')
                num = addr_info.get('house_number', '')
                address = f"{street} {num}".strip() or f"{city}, Argentina"
                
                leads.append({
                    'name': raw_name,
                    'city': city,
                    'query_rubro': rubro_query,
                    'raw_phone': raw_phone,
                    'raw_email': raw_email,
                    'website': raw_web or '',
                    'address': address,
                    'osm_city_check': osm_locality,
                    'snippet': display_name,
                    'source': 'Nominatim OSM'
                })
    except Exception as e:
        print(f"⚠️ Error en Nominatim ({q}): {e}")
        
    return leads

# -------------------------------------------------------------
# SOURCE 2B: DuckDuckGo HTML Search (Superior Local Precision)
# -------------------------------------------------------------
def get_duckduckgo_search_leads(rubro_query, city="Paraná"):
    city_clean = remove_accents(city)
    prov = CITY_PROVINCES.get(city_clean.lower().strip(), "Argentina")
    q = f"{rubro_query} {city_clean} {prov}"
    leads = []
    try:
        r = requests.post(
            "https://html.duckduckgo.com/html/",
            data={"q": q},
            headers={
                "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
                "Accept-Language": "es-AR,es;q=0.9",
            },
            timeout=10,
        )
        if r.status_code == 200:
            soup = BeautifulSoup(r.text, "html.parser")
            for res in soup.select(".result"):
                a_tag = res.select_one("a.result__a")
                snip_tag = res.select_one(".result__snippet")
                if not a_tag:
                    continue
                title = a_tag.get_text(strip=True)
                link = a_tag.get("href", "")
                if "uddg=" in link:
                    m_u = re.search(r"uddg=([^&]+)", link)
                    if m_u:
                        link = urllib.parse.unquote(m_u.group(1))
                if not link.startswith("http"):
                    continue
                if any(dom in link.lower() for dom in DIRECTORY_DOMAINS):
                    continue
                snippet = snip_tag.get_text(" ", strip=True) if snip_tag else ""
                phones_in_snip = PHONE_REGEX.findall(snippet)
                emails_in_snip = EMAIL_REGEX.findall(snippet)
                clean_name = re.split(r"[-|–—]", title)[0].strip()
                if len(clean_name) > 3:
                    leads.append({
                        'name': clean_name,
                        'city': city,
                        'query_rubro': rubro_query,
                        'raw_phone': phones_in_snip[0] if phones_in_snip else None,
                        'raw_email': emails_in_snip[0] if emails_in_snip else None,
                        'website': link,
                        'address': f"{city}, Argentina",
                        'snippet': f"{title} {snippet}",
                        'source': 'DuckDuckGo Search'
                    })
    except Exception as e:
        print(f"⚠️ Error en DuckDuckGo ({q}): {e}")
    return leads

# -------------------------------------------------------------
# SOURCE 2: Bing Web Search (High-Reliability Organic Results)
# -------------------------------------------------------------
def decode_bing_url(u_param):
    if not u_param:
        return None
    if u_param.startswith("a1"):
        b64 = u_param[2:]
        pad = len(b64) % 4
        if pad:
            b64 += "=" * (4 - pad)
        try:
            return base64.urlsafe_b64decode(b64).decode("utf-8", errors="ignore")
        except Exception:
            return None
    return None

def get_bing_search_leads(rubro_query, city="Santa Fe"):
    city_clean = remove_accents(city)
    prov = CITY_PROVINCES.get(city_clean.lower().strip(), "Argentina")
    q = f'{rubro_query} "{city_clean}" "{prov}" contacto'
    url = f"https://www.bing.com/search?q={urllib.parse.quote(q)}"
    
    leads = []
    try:
        r = requests.get(url, headers=HEADERS, timeout=8)
        if r.status_code == 200:
            soup = BeautifulSoup(r.text, 'html.parser')
            for item in soup.select('.b_algo'):
                h2 = item.select_one('h2')
                a_tag = h2.select_one('a') if h2 else None
                snippet_p = item.select_one('.b_caption p')
                
                if not a_tag:
                    continue
                
                title = a_tag.get_text(strip=True)
                link = a_tag.get('href', '')
                snippet = snippet_p.get_text(strip=True) if snippet_p else ''
                
                # Decode Bing tracking URL if present
                if '/ck/a' in link:
                    m_u = re.search(r'[?&]u=([^&]+)', link)
                    if m_u:
                        decoded = decode_bing_url(m_u.group(1))
                        if decoded:
                            link = decoded
                
                if any(dom in link.lower() for dom in DIRECTORY_DOMAINS):
                    continue
                
                # Extract any phone or email from snippet
                phones_in_snip = PHONE_REGEX.findall(snippet)
                emails_in_snip = EMAIL_REGEX.findall(snippet)
                
                # Clean title (remove pipe suffix like | Home, - Tienda)
                clean_name = re.split(r'[-|–—]', title)[0].strip()
                if len(clean_name) > 3:
                    leads.append({
                        'name': clean_name,
                        'city': city,
                        'query_rubro': rubro_query,
                        'raw_phone': phones_in_snip[0] if phones_in_snip else None,
                        'raw_email': emails_in_snip[0] if emails_in_snip else None,
                        'website': link,
                        'address': f"{city}, Argentina",
                        'snippet': snippet,
                        'source': 'Bing Web Search'
                    })
    except Exception as e:
        print(f"⚠️ Error en Bing Search ({q}): {e}")
        
    return leads

# -------------------------------------------------------------
# SOURCE 3: Deep Website Contact & Digital Tool Crawler
# -------------------------------------------------------------
CHATBOT_SIGNATURES = {
    'Botmaker': ['botmaker.com', 'bm-webchat'],
    'Cliengo': ['cliengo.com', 'lw.cliengo'],
    'Zenvia/Sirena': ['zenvia.com', 'sirena.app', 'getsirena.com'],
    'ManyChat': ['manychat.com'],
    'Kommo/amoCRM': ['kommo.com', 'amocrm.com'],
    'Tidio': ['tidio.co', 'tidiochat'],
    'Crisp': ['crisp.chat'],
    'Intercom': ['intercom.io', 'intercomcdn.com'],
    'Zendesk Chat': ['zdassets.com', 'zopim.com'],
    'JivoChat': ['jivosite.com', 'jivochat.com'],
    'Chatwoot': ['chatwoot'],
    'Wati': ['wati.io'],
    'Landbot': ['landbot.io'],
    'Tawk.to': ['tawk.to'],
    'Respond.io': ['respond.io'],
    'Botpress/Voiceflow': ['botpress', 'voiceflow', 'chatling'],
}

TURNERO_SIGNATURES = {
    'DrApp': ['drapp.com.ar', 'drapp.com'],
    'TurnosWeb': ['turnosweb.com'],
    'Alephoo': ['alephoo.com'],
    'Integrando Salud': ['integrandosalud.com'],
    'AgendaPro': ['agendapro.com'],
    'Medilink': ['medilink'],
    'Doctoralia': ['doctoralia.com', 'docplanner.com'],
    'Wiri Salud': ['wiri.salud'],
    'Calendly': ['calendly.com'],
}

MEGA_INSTITUTION_KEYWORDS = [
    'sanatorio la entrerriana', 'clinica modelo', 'sanatorio rio',
    'sanatorio adventista', 'hospital italiano', 'hospital britanico',
    'hospital aleman', 'hospital austral', 'sanatorio allende',
    'sanatorio parque', 'grupo orono', 'sanatorio mapaci'
]

def classify_clinic_digital_priority(name, digital_signals):
    """Returns (prioridad_label, herramientas_summary) for sofia_clinicas leads."""
    n = remove_accents(name).lower().strip()
    chatbots = sorted(digital_signals.get('chatbots', set()))
    turneros = sorted(digital_signals.get('turneros', set()))
    has_wa = digital_signals.get('has_wa_link', False)
    has_web = digital_signals.get('has_web', False)

    tools_parts = []
    if chatbots:
        tools_parts.append("Bot/Chat: " + ", ".join(chatbots))
    if turneros:
        tools_parts.append("Turnero: " + ", ".join(turneros))
    if has_wa:
        tools_parts.append("WhatsApp manual en web")

    if not tools_parts:
        herramientas = "Sin bot ni turnero detectado" if has_web else "Sin web / solo teléfono"
    else:
        herramientas = " | ".join(tools_parts)

    if any(k in n for k in MEGA_INSTITUTION_KEYWORDS):
        prioridad = "Revisar (Gran institución)"
    elif chatbots:
        prioridad = "Revisar (Usa chat/bot web)"
    elif turneros:
        prioridad = "Media (Usa turnero web)"
    else:
        prioridad = "Alta (Sin bot ni turnero)"

    return prioridad, herramientas

def crawl_website_for_contacts(url, timeout=5):
    """Crawls website looking for WhatsApp links, phone numbers, emails, and chatbot/booking tools."""
    phones = set()
    emails = set()
    digital_signals = {
        'chatbots': set(),
        'turneros': set(),
        'has_wa_link': False,
        'has_web': False,
        'text_norm': '',
    }
    if not url or not url.startswith('http'):
        return phones, emails, digital_signals
        
    def _extract_from_html(html_text):
        nonlocal phones, emails
        html_lower = html_text.lower()
        soup = BeautifulSoup(html_text, 'html.parser')
        text = soup.get_text(" ", strip=True)
        digital_signals['text_norm'] += " " + remove_accents(text[:8000]).lower()

        # Detect chatbots / messaging widgets
        for label, patterns in CHATBOT_SIGNATURES.items():
            if any(pat in html_lower for pat in patterns):
                digital_signals['chatbots'].add(label)

        # Detect online appointment / medical booking portals
        for label, patterns in TURNERO_SIGNATURES.items():
            if any(pat in html_lower for pat in patterns):
                digital_signals['turneros'].add(label)
        
        # Check emails
        for m in EMAIL_REGEX.findall(html_text):
            em = clean_email_address(m)
            if em:
                emails.add(em)
                
        # Check phones
        for p in PHONE_REGEX.findall(text):
            phones.add(p)
            
        # Check links
        for a in soup.find_all('a', href=True):
            href = a['href']
            href_lower = href.lower()
            link_text = remove_accents(a.get_text(strip=True)).lower()
            if href.startswith('mailto:'):
                em = clean_email_address(href.replace('mailto:', '').split('?')[0])
                if em:
                    emails.add(em)
            elif 'wa.me/' in href_lower or 'api.whatsapp.com/send' in href_lower:
                digital_signals['has_wa_link'] = True
                m = re.search(r'\d{8,15}', href)
                if m:
                    phones.add(m.group(0))
            elif href.startswith('tel:'):
                phones.add(href.replace('tel:', '').strip())
            elif not digital_signals['turneros'] and any(
                k in href_lower for k in ['turnos-online', 'turnosonline', 'turnero', 'autogestion', 'portalpacientes', 'portal-pacientes', 'sacar-turno', 'mis-turnos']
            ):
                digital_signals['turneros'].add('Turnero Web Propio')
            elif not digital_signals['turneros'] and any(
                k in link_text for k in ['turnos online', 'autogestion', 'portal de pacientes', 'sacar turno online']
            ) and 'wa.me' not in href_lower and 'whatsapp' not in href_lower:
                digital_signals['turneros'].add('Turnero Web Propio')
        return soup

    try:
        r = requests.get(url, headers=HEADERS, timeout=timeout)
        if r.status_code == 200:
            digital_signals['has_web'] = True
            soup = _extract_from_html(r.text)
            
            # If no email on homepage, try to find contact link
            if not emails:
                contact_href = None
                for a in soup.find_all('a', href=True):
                    h = a['href'].lower()
                    t = a.get_text(strip=True).lower()
                    if any(k in h or k in t for k in ['contacto', 'contact', 'nosotros']):
                        if a['href'].startswith('http'):
                            contact_href = a['href']
                        elif a['href'].startswith('/'):
                            parsed = urllib.parse.urlparse(url)
                            contact_href = f"{parsed.scheme}://{parsed.netloc}{a['href']}"
                        break
                
                if not contact_href:
                    parsed = urllib.parse.urlparse(url)
                    contact_href = f"{parsed.scheme}://{parsed.netloc}/contacto"
                
                if contact_href and contact_href != url:
                    try:
                        rc = requests.get(contact_href, headers=HEADERS, timeout=timeout)
                        if rc.status_code == 200:
                            _extract_from_html(rc.text)
                    except Exception:
                        pass
    except Exception:
        pass
        
    return phones, emails, digital_signals

# -------------------------------------------------------------
# MASTER EXTRACTION PIPELINE
# -------------------------------------------------------------
TARGET_CATEGORIES = [
    # Ferreterías & Buloneras
    "ferreteria",
    "bulonera",
    "tornilleria",
    "herramientas industriales",
    
    # Distribuidoras & Mayoristas
    "distribuidora mayorista",
    "mayorista alimentos bebidas",
    "distribuidora limpieza",
    
    # Repuestos automotor & motos
    "repuestos automotor",
    "repuestos motos",
    "lubricentro",
    
    # Supermercados & Autoservicios
    "supermercado mayorista",
    "autoservicio",
    
    # Construcción & Corralones
    "corralon materiales",
    
    # Pinturerías
    "pintureria",
    
    # Sanitarios & Plomería
    "sanitarios y griferia",
    
    # Electricidad e Iluminación
    "electricidad e iluminacion"
]

CLINIC_NOMINATIM_CATEGORIES = [
    "centro medico",
    "clinica medica",
    "policonsultorio",
    "consultorio medico",
    "clinica odontologica",
    "consultorio odontologico",
    "centro oftalmologico",
    "kinesiologia",
    "diagnostico por imagenes",
    "laboratorio analisis clinicos",
    "sanatorio",
    "instituto medico"
]

CLINIC_BING_RUBROS = [
    "centro medico",
    "policonsultorio",
    "clinica medica",
    "consultorios medicos",
    "clinica odontologica",
    "odontologia implantes",
    "centro oftalmologico",
    "clinica de ojos",
    "kinesiologia rehabilitacion",
    "laboratorio analisis clinicos",
    "diagnostico por imagenes ecografia",
    "instituto medico especialidades",
    "cardiologia traumatologia dermatologia",
    "sanatorio privado"
]

ACTUALIZADOR_BING_RUBROS = [
    "distribuidora mayorista",
    "mayorista golosinas alimentos",
    "distribuidora limpieza",
    "ferreteria industrial",
    "bulonera",
    "repuestos automotor mayorista",
    "corralon materiales construccion",
    "supermercado mayorista",
    "sanitarios griferia",
    "pintureria mayorista",
    "distribuidora bebidas",
    "bazar por mayor"
]

def run_prospector_scan(
    cities=["Santa Fe", "Rosario", "Rafaela", "Venado Tuerto"],
    target_leads=100,
    target_emails=25,
    export_excel=True,
    save_to_db=True,
    campaign="actualizador_pro"
):
    is_clinicas = (campaign == "sofia_clinicas")
    nominatim_cats = CLINIC_NOMINATIM_CATEGORIES if is_clinicas else TARGET_CATEGORIES
    bing_rubros = CLINIC_BING_RUBROS if is_clinicas else ACTUALIZADOR_BING_RUBROS
    product_title = "SOFÍA AI — CENTROS MÉDICOS & CONSULTORIOS" if is_clinicas else "SÚPER ACTUALIZADOR PRO v2.0"
    niches_label = (
        "Centros Médicos, Policonsultorios, Clínicas, Odontología, Oftalmología, Kinesiología y Diagnóstico"
        if is_clinicas
        else "Ferreterías, Mayoristas, Repuestos, Supermercados, Corralones, Sanitarios"
    )
    entity_plural = "centros médicos" if is_clinicas else "comercios"

    print("=" * 80)
    print("🚀 SOFÍA AI AGENCY — MOTOR DE PROSPECCIÓN COMERCIAL B2B")
    print(f"🎯 PRODUCTO: {product_title} (Campaña: {campaign})")
    print(f"📍 CIUDADES OBJETIVO: {', '.join(cities).upper()}")
    print(f"🛒 NICHOS: {niches_label}")
    print(f"🎯 META: Extraer al menos {target_emails} {entity_plural} con Email Comercial verificado")
    print("=" * 80)
    
    raw_seeds = []
    seen_keys = set()

    # 0. Gather Seeds via Overpass OSM exact city bounding box (for sofia_clinicas)
    if is_clinicas:
        for city in cities:
            print(f"\n📍 [OVERPASS OSM] Barriendo mapa exacto de {city} (clínicas, consultorios, odontologías, kinesiologías, laboratorios)...")
            seeds = get_overpass_clinic_leads(city=city)
            print(f"   → {len(seeds)} establecimientos de salud encontrados en mapa de {city}.")
            for s in seeds:
                key = (remove_accents(s['name']).lower().strip(), city.lower())
                if key not in seen_keys:
                    seen_keys.add(key)
                    raw_seeds.append(s)

    # 1. Gather Seeds via Nominatim
    for city in cities:
        print(f"\n🗺️ [NOMINATIM OSM] Escaneando {city}...")
        for cat in nominatim_cats:
            seeds = get_nominatim_leads(cat, city=city)
            for s in seeds:
                key = (remove_accents(s['name']).lower().strip(), city.lower())
                if key not in seen_keys:
                    seen_keys.add(key)
                    raw_seeds.append(s)
            time.sleep(0.2)
            
    # 2. Gather Seeds via DuckDuckGo (high local accuracy) + Bing Search
    seen_domains = set()
    for city in cities:
        print(f"🔎 [DUCKDUCKGO] Buscando clínicas, consultorios y laboratorios con web en {city}...")
        for cat in bing_rubros:
            seeds = get_duckduckgo_search_leads(cat, city=city)
            for s in seeds:
                dom = urllib.parse.urlparse(s.get('website', '')).netloc.lower().replace('www.', '')
                key = (remove_accents(s['name']).lower().strip(), city.lower())
                if dom and dom in seen_domains:
                    continue
                if key not in seen_keys:
                    seen_keys.add(key)
                    if dom:
                        seen_domains.add(dom)
                    raw_seeds.append(s)
            time.sleep(0.7)

    for city in cities:
        print(f"🌐 [BING SEARCH] Complementando búsqueda web en {city}...")
        for cat in bing_rubros:
            seeds = get_bing_search_leads(cat, city=city)
            for s in seeds:
                dom = urllib.parse.urlparse(s.get('website', '')).netloc.lower().replace('www.', '')
                key = (remove_accents(s['name']).lower().strip(), city.lower())
                if dom and dom in seen_domains:
                    continue
                if key not in seen_keys:
                    seen_keys.add(key)
                    if dom:
                        seen_domains.add(dom)
                    raw_seeds.append(s)
            time.sleep(0.2)

    print(f"\n📦 TOTAL DE SEMILLAS DETECTADAS: {len(raw_seeds)}")
    print("🔬 Normalizando teléfonos E.164 (+54 9...), verificando ciudad exacta y analizando herramientas web...")
    
    processed_leads = []
    seen_phones = set()
    seen_emails = set()
    email_count = 0
    skipped_off_city = 0
    
    for idx, s in enumerate(raw_seeds, 1):
        name = s['name']
        city = s['city']
        website = s.get('website', '')
        if is_clinicas and is_excluded_clinic_lead(name, website):
            continue
        rubro = classify_rubro(name, s.get('query_rubro', ''), campaign=campaign)
        address = s.get('address', f"{city}, Argentina")
        
        candidate_phones = []
        if s.get('raw_phone'):
            candidate_phones.extend(str(s['raw_phone']).split(';'))
            
        candidate_emails = []
        if s.get('raw_email'):
            candidate_emails.append(s['raw_email'])
            
        # Crawl website if present to harvest extra email/whatsapp & detect digital tools
        digital_signals = {'chatbots': set(), 'turneros': set(), 'has_wa_link': False, 'has_web': False, 'text_norm': ''}
        if website and website.startswith('http'):
            web_phones, web_emails, digital_signals = crawl_website_for_contacts(website, timeout=4)
            candidate_phones.extend(list(web_phones))
            candidate_emails.extend(list(web_emails))
            
        # Normalise phone
        valid_phone = None
        for ph in candidate_phones:
            cleaned = clean_phone_number(ph, city=city)
            if cleaned:
                valid_phone = cleaned
                break
                
        # Normalise email
        valid_email = None
        for em in candidate_emails:
            clem = clean_email_address(em)
            if clem:
                valid_email = clem
                break
                
        # Only retain leads that have at least a phone or an email
        if not valid_phone and not valid_email:
            continue

        # Strict geographic verification for sofia_clinicas
        if is_clinicas and not verify_lead_city(s, valid_phone, valid_email, digital_signals.get('text_norm', ''), city):
            skipped_off_city += 1
            continue
            
        # Deduplicate
        if valid_phone and valid_phone in seen_phones:
            continue
        if valid_email and valid_email in seen_emails:
            continue
            
        if valid_phone:
            seen_phones.add(valid_phone)
        if valid_email:
            seen_emails.add(valid_email)
            email_count += 1
            
        wa_link = f"https://wa.me/{valid_phone}" if valid_phone else ""
        prioridad, herramientas = (
            classify_clinic_digital_priority(name, digital_signals)
            if is_clinicas
            else ("Estándar", "")
        )
        
        lead_dict = {
            'id': len(processed_leads) + 1,
            'nombre': name,
            'rubro': rubro,
            'ciudad': city,
            'direccion': address,
            'whatsapp_link': wa_link,
            'telefono': valid_phone or '',
            'email': valid_email or '',
            'website': website or '',
            'prioridad': prioridad,
            'herramientas': herramientas,
            'estado': 'Pendiente',
            'campana': campaign,
            'fuente': s.get('source', 'Web')
        }
        
        processed_leads.append(lead_dict)
        extra_tag = f" | {prioridad} ({herramientas})" if is_clinicas else ""
        print(f"  [{len(processed_leads):02d}] ✅ {name:<32} | {city:<10} | WA: +{valid_phone or 'Sin WA':<15} | Email: {valid_email or 'No detectado':<25} | [{rubro}]{extra_tag}")
        
        if email_count >= target_emails or len(processed_leads) >= target_leads:
            print(f"\n🎯 Meta alcanzada: {email_count} {entity_plural} con email ({len(processed_leads)} prospectos totales).")
            break

    print("\n" + "=" * 80)
    print(f"🎉 EXTRACCIÓN COMPLETADA: {len(processed_leads)} {entity_plural.upper()} ({email_count} CON EMAIL | {skipped_off_city} descartados fuera de ciudad)")
    print("=" * 80)

    # 3. Save to Database
    if save_to_db and SessionLocal and Prospect:
        try:
            db = SessionLocal()
            existing_db_phones = set(
                p[0] for p in db.query(Prospect.phone).filter(Prospect.campaign == campaign).all() if p[0]
            )
            existing_db_emails = set(
                p[0] for p in db.query(Prospect.email).filter(Prospect.campaign == campaign).all() if p[0]
            )
            added_db_count = 0
            enriched_email_count = 0

            for lead in processed_leads:
                tel = lead.get('telefono') or None
                em = lead.get('email') or None

                # Check if phone already in DB for this campaign
                if tel and tel in existing_db_phones:
                    if em:
                        p_rec = db.query(Prospect).filter(
                            Prospect.phone == tel,
                            Prospect.campaign == campaign
                        ).first()
                        if p_rec and not p_rec.email:
                            p_rec.email = em
                            existing_db_emails.add(em)
                            enriched_email_count += 1
                    continue

                # Check if email already in DB for this campaign
                if em and em in existing_db_emails:
                    continue

                if tel or em:
                    notes_str = (
                        f"Prioridad: {lead['prioridad']} | Herramientas: {lead['herramientas']} | Dir: {lead['direccion']} | Web: {lead['website']} | Fuente: {lead['fuente']}"
                        if is_clinicas
                        else f"Dir: {lead['direccion']} | Web: {lead['website']} | Fuente: {lead['fuente']}"
                    )
                    prospect = Prospect(
                        name=lead['nombre'],
                        phone=tel,
                        email=em,
                        city=lead['ciudad'],
                        campaign=lead['campana'],
                        business_type=lead['rubro'],
                        status="pending",
                        notes=notes_str,
                        conversation_history="[]"
                    )
                    db.add(prospect)
                    if tel:
                        existing_db_phones.add(tel)
                    if em:
                        existing_db_emails.add(em)
                    added_db_count += 1

            db.commit()
            print(f"💾 Guardados en Base de Datos ({campaign}): {added_db_count} nuevos prospectos ({enriched_email_count} enriquecidos con email).")

            try:
                from prospector.export_leads_excel import export_leads_to_excel as sync_excel
                out_file = sync_excel(campaign=campaign)
                print(f"📊 Excel oficial '{out_file}' sincronizado.")
            except Exception as e_sync:
                print(f"⚠️ Error sincronizando Excel oficial: {e_sync}")

            db.close()
        except Exception as db_err:
            print(f"⚠️ Error guardando en base de datos: {db_err}")

    # 4. Export to Excel
    excel_path = None
    if export_excel and processed_leads:
        excel_path = export_leads_to_excel(processed_leads, cities, campaign=campaign)

    return processed_leads, excel_path

# -------------------------------------------------------------
# EXCEL EXPORTER (BEAUTIFUL FORMATTED WORKBOOK)
# -------------------------------------------------------------
def export_leads_to_excel(leads, cities, campaign="actualizador_pro"):
    is_clinicas = (campaign == "sofia_clinicas")
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Prospectos Centros Médicos" if is_clinicas else "Prospectos Actualizador PRO"
    
    # Headers
    if is_clinicas:
        headers = [
            "ID",
            "Nombre del Centro",
            "Especialidad / Rubro",
            "Prioridad",
            "Herramientas Detectadas",
            "Ciudad",
            "Dirección",
            "WhatsApp Directo (Clic para Chat)",
            "Teléfono E.164",
            "Email Comercial",
            "Sitio Web",
            "Estado",
            "Campaña",
            "Fecha Extracción"
        ]
    else:
        headers = [
            "ID",
            "Nombre del Comercio",
            "Rubro Comercial",
            "Ciudad",
            "Dirección",
            "WhatsApp Directo (Clic para Chat)",
            "Teléfono E.164",
            "Email Comercial",
            "Sitio Web",
            "Estado",
            "Campaña",
            "Fecha Extracción"
        ]
    
    ws.append(headers)
    
    # Styling
    header_fill = PatternFill(start_color="0F766E" if is_clinicas else "1B365D", end_color="0F766E" if is_clinicas else "1B365D", fill_type="solid")
    header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    data_font = Font(name="Calibri", size=10)
    link_font = Font(name="Calibri", size=10, color="0000FF", underline="single")
    border_side = Side(style="thin", color="E0E0E0")
    thin_border = Border(left=border_side, right=border_side, top=border_side, bottom=border_side)
    prio_fills = {
        "Alta": PatternFill(start_color="DCFCE7", end_color="DCFCE7", fill_type="solid"),
        "Media": PatternFill(start_color="FEF9C3", end_color="FEF9C3", fill_type="solid"),
        "Revisar": PatternFill(start_color="FFEDD5", end_color="FFEDD5", fill_type="solid"),
    }
    
    for col_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    
    today_str = datetime.now().strftime("%Y-%m-%d")
    
    for row_idx, lead in enumerate(leads, start=2):
        wa_val = lead.get('whatsapp_link', '')
        
        if is_clinicas:
            row_data = [
                lead.get('id'),
                lead.get('nombre'),
                lead.get('rubro'),
                lead.get('prioridad', 'Alta (Sin bot ni turnero)'),
                lead.get('herramientas', ''),
                lead.get('ciudad'),
                lead.get('direccion'),
                wa_val if wa_val else "Sin WhatsApp",
                f"+{lead.get('telefono')}" if lead.get('telefono') else "",
                lead.get('email', ''),
                lead.get('website', ''),
                lead.get('estado', 'Pendiente'),
                lead.get('campana', campaign),
                today_str
            ]
            wa_col = 8
            center_cols = (1, 4, 6, 9, 12, 13, 14)
        else:
            row_data = [
                lead.get('id'),
                lead.get('nombre'),
                lead.get('rubro'),
                lead.get('ciudad'),
                lead.get('direccion'),
                wa_val if wa_val else "Sin WhatsApp",
                f"+{lead.get('telefono')}" if lead.get('telefono') else "",
                lead.get('email', ''),
                lead.get('website', ''),
                lead.get('estado', 'Pendiente'),
                lead.get('campana', campaign),
                today_str
            ]
            wa_col = 6
            center_cols = (1, 4, 7, 10, 11, 12)
        ws.append(row_data)
        
        # Apply borders and formats
        for col_idx in range(1, len(headers) + 1):
            c = ws.cell(row=row_idx, column=col_idx)
            c.border = thin_border
            c.font = data_font
            
            # Hyperlink for WhatsApp
            if col_idx == wa_col and wa_val:
                c.hyperlink = wa_val
                c.font = link_font
                c.alignment = Alignment(horizontal="center")
            elif is_clinicas and col_idx == 4:
                prio_text = str(c.value or '')
                for k_prefix, p_fill in prio_fills.items():
                    if prio_text.startswith(k_prefix):
                        c.fill = p_fill
                        c.font = Font(name="Calibri", size=10, bold=True)
                        break
                c.alignment = Alignment(horizontal="center")
            elif col_idx in center_cols:
                c.alignment = Alignment(horizontal="center")
            else:
                c.alignment = Alignment(horizontal="left")
                
    # Auto-adjust column widths
    for col in ws.columns:
        max_len = max(len(str(cell.value or '')) for cell in col)
        col_letter = get_column_letter(col[0].column)
        ws.column_dimensions[col_letter].width = min(max(max_len + 3, 12), 40)
        
    ws.row_dimensions[1].height = 28
    
    prefix = "prospectos_clinicas" if is_clinicas else "prospectos_actualizador"
    filename = f"{prefix}_{'_'.join(remove_accents(c).lower() for c in cities)}_{today_str}.xlsx"
    filepath = os.path.join(PARENT_DIR, filename)
    wb.save(filepath)
    print(f"\n📊 Archivo Excel generado con éxito:")
    print(f"👉 {filepath}")
    return filepath

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Motor de prospección comercial B2B (Actualizador PRO / Sofía Clínicas)")
    parser.add_argument("--campaign", type=str, default="actualizador_pro", choices=["actualizador_pro", "sofia_clinicas"], help="Campaña a prospectar (default: actualizador_pro)")
    parser.add_argument("--cities", nargs="+", default=None, help="Ciudades a escanear")
    parser.add_argument("--target-emails", type=int, default=25, help="Objetivo mínimo de emails comerciales a recolectar (default: 25)")
    parser.add_argument("--target-leads", type=int, default=80, help="Límite máximo total de prospectos a extraer (default: 80)")
    parser.add_argument("--no-db", action="store_true", help="No persistir en PostgreSQL")
    
    args = parser.parse_args()
    default_cities = (
        ["Paraná", "Santa Fe", "Rosario"]
        if args.campaign == "sofia_clinicas"
        else ["Santa Fe", "Rosario", "Rafaela", "Venado Tuerto"]
    )
    run_prospector_scan(
        cities=args.cities or default_cities,
        target_emails=args.target_emails,
        target_leads=args.target_leads,
        save_to_db=not args.no_db,
        campaign=args.campaign
    )
