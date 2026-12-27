"""Conservative candidate suggestions; never creates or approves a match."""
import re
from collections import defaultdict

# Visual lookalikes occur in manufacturer model identifiers. The full sequence,
# including suffixes, is retained; normalization is only used for suggestions.
LOOKALIKES = str.maketrans('abekmhopctyx', 'авекмнорстух')


def tokens(value):
    value = str(value or '').casefold().translate(LOOKALIKES)
    return re.findall(r'[a-zа-яё0-9]+', value)


def contains_sequence(haystack, needle):
    return bool(needle) and any(haystack[i:i + len(needle)] == needle
                                for i in range(len(haystack) - len(needle) + 1))


def possible_model_suffix(name, article):
    """Flag identifier-like continuations even when that variant is not in our catalogue."""
    if not article:
        return False
    for i in range(len(name) - len(article)):
        if name[i:i + len(article)] != article:
            continue
        following = name[i + len(article)]
        if len(following) == 1 or any(char.isdigit() for char in following):
            return True
    return False


class CandidateIndex:
    def __init__(self, products):
        self.products = {}
        self.by_gtin = defaultdict(set)
        self.by_token = defaultdict(set)
        for product in products:
            article = tokens(product.article)
            brand = tokens(product.manufacturer)
            self.products[product.pk] = (product, article, brand)
            if product.gtin:
                self.by_gtin[product.gtin.strip()].add(product.pk)
            for token in set(article):
                if len(token) >= 2 and any(char.isdigit() for char in token):
                    self.by_token[token].add(product.pk)

    def suggest(self, row, limit=5):
        name = tokens(row.get('name', ''))
        source_article = tokens(row.get('article', '')) if row.get('article_explicit') else []
        source_brand = tokens(row.get('manufacturer', ''))
        gtin = str(row.get('gtin') or '').strip()
        ids = set(self.by_gtin.get(gtin, ())) if gtin else set()
        for token in set(name + source_article):
            ids.update(self.by_token.get(token, ()))
        recognized_articles = []
        for pk in ids:
            _, article, brand = self.products[pk]
            brand_ok = bool(brand) and (brand == source_brand or
                                        (not source_brand and contains_sequence(name, brand)))
            if brand_ok and article and contains_sequence(name, article):
                recognized_articles.append((brand, article))
        results = []
        for pk in ids:
            product, article, brand = self.products[pk]
            same_gtin = bool(gtin and product.gtin and gtin == product.gtin.strip())
            brand_ok = bool(brand) and (brand == source_brand or
                                        (not source_brand and contains_sequence(name, brand)))
            article_equal = bool(article and source_article and article == source_article)
            article_in_name = bool(article and contains_sequence(name, article))
            if not same_gtin and not (brand_ok and (article_equal or article_in_name)):
                continue
            issues = []
            if gtin and product.gtin and gtin != product.gtin.strip():
                issues.append('штрихкоды различаются')
            if same_gtin and len(self.by_gtin[gtin]) > 1:
                issues.append('штрихкод встречается у нескольких карточек')
            if article and any(other_brand == brand and len(other) > len(article) and
                               other[:len(article)] == article for other_brand, other in recognized_articles):
                issues.append('в названии указана более длинная модель: проверьте модификацию')
            elif article_in_name and possible_model_suffix(name, article):
                issues.append('после артикула есть возможный суффикс: проверьте модификацию')
            if row.get('manufacturer_explicit') and row.get('manufacturer') and \
                    product.manufacturer.strip().casefold() != row['manufacturer'].strip().casefold():
                issues.append('различается производитель')
            if row.get('article_explicit') and row.get('article') and \
                    product.article.strip().casefold() != row['article'].strip().casefold():
                issues.append('различается артикул')
            conflict = bool(issues)
            reason = ('Совпадает штрихкод' if same_gtin else
                      'Совпадают производитель и артикул' if article_equal else
                      'Артикул найден в названии')
            if conflict:
                reason += '; ' + ', '.join(issues)
            # A longer complete article is a better hint, but short prefixes can
            # still describe another modification. All suggestions need review.
            score = (int(same_gtin), int(article_equal), len(article), sum(map(len, article)))
            results.append((score, product, reason, conflict, issues == ['штрихкоды различаются']))
        results.sort(key=lambda item: (-item[0][0], -item[0][1], -item[0][2], -item[0][3], item[1].pk))
        return [{'product': product, 'reason': reason, 'conflict': conflict, 'gtin_reviewable': reviewable}
                for _, product, reason, conflict, reviewable in results[:limit]]
