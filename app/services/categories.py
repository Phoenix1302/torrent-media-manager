def normalize_media_type(media_type: str, fallback="movie") -> str:
    if not media_type:
        return fallback
    cleaned = str(media_type).strip().lower()
    category_to_type = {
        "films": "movie",
        "film": "movie",
        "movie": "movie",
        "movies": "movie",
        "кино": "movie",
        "фильм": "movie",
        "фильмы": "movie",
        "serials": "tv",
        "serial": "tv",
        "tv": "tv",
        "series": "tv",
        "шоу": "tv",
        "сериал": "tv",
        "сериалы": "tv",
        "anime": "anime",
        "аниме": "anime",
        "mults": "cartoon",
        "mult": "cartoon",
        "cartoon": "cartoon",
        "cartoons": "cartoon",
        "animation": "cartoon",
        "мультфильм": "cartoon",
        "мультфильмы": "cartoon",
        "мультики": "cartoon",
        "мульт": "cartoon",
    }
    return category_to_type.get(cleaned, fallback)


def media_format(library: str, requested: str = '') -> str:
    if library in ('movie', 'tv'):
        return library
    if requested in ('movie', 'tv'):
        return requested
    return 'tv' if library == 'anime' else 'movie'


def get_category_for_media_type(media_type: str):
    category_map = {
        "movie": "films",
        "tv": "serials",
        "anime": "anime",
        "cartoon": "mults",
    }

    return category_map.get(media_type, "media")
