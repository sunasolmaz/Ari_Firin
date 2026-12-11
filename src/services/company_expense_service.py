# src/services/company_expense_service.py
"""
Genel Şirket & Ortak Giderleri Servisi
Şube ve imalathane işletme giderleri haricinde, şirket ortaklarının
şirketten aldıkları paralar, özel harcamalar, kurumsal temsil ve genel merkez
harcamalarını yönetir.
"""

from typing import List, Dict, Optional, Tuple
from decimal import Decimal
from datetime import datetime, date
import re

from ..core.database import db
from ..core.logger import logger
from ..core.decimal_utils import to_decimal


_UNSET = object()
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MAX_AMOUNT = Decimal("9999999999999.99")


class CompanyExpenseService:
    """Genel Şirket ve Ortak Harcamaları Servisi (Şube ve Genel Merkez tam izolasyonlu)"""

    DEFAULT_CATEGORIES = [
        "Ortak Özel Harcama",
        "Ortak Avans / Kâr Payı Çekimi",
        "Şirket Temsil & Ağırlama",
        "Genel Merkez & Yönetim Gideri",
        "Resmi Harç, Noter & Hukuk",
        "Taşıt, Akaryakıt & Seyahat",
        "Finans & Bankacılık Masrafı",
        "Diğer Şirket Gideri"
    ]

    PAYMENT_METHODS = [
        "Nakit",
        "Şirket Kredi Kartı",
        "Banka Transferi / EFT",
        "Ortak Şahsi Kredi Kartı",
        "Diğer"
    ]

    @staticmethod
    def _normalize_branch_id(branch_id: Optional[int]) -> Optional[int]:
        """Şube ID değerini güvenlik açısından doğrular (None = Genel Merkez, int > 0 = Şube)."""
        if branch_id is None:
            return None
        if isinstance(branch_id, bool) or not isinstance(branch_id, int) or branch_id <= 0:
            raise ValueError(f"Geçersiz şube kimliği: {branch_id!r}")
        return int(branch_id)

    @classmethod
    def _build_branch_filter(cls, branch_id: Optional[int], alias: str = "") -> Tuple[str, List[int]]:
        """
        Genel Merkez (branch_id=None -> branch_id IS NULL) ile
        şube kayıtlarını (branch_id=X -> branch_id = %s) kesin olarak izole eder.
        """
        norm_id = cls._normalize_branch_id(branch_id)
        prefix = f"{alias}." if alias else ""
        if norm_id is None:
            return f"{prefix}branch_id IS NULL", []
        return f"{prefix}branch_id = %s", [norm_id]

    @staticmethod
    def _normalize_date(value: Optional[object], allow_none: bool = True) -> Optional[str]:
        """Tarih değerini YYYY-MM-DD biçiminde doğrular."""
        if value is None or str(value).strip() == "":
            return None if allow_none else datetime.now().date().strftime("%Y-%m-%d")
        if isinstance(value, (datetime, date)):
            return value.strftime("%Y-%m-%d")
        date_str = str(value).strip()[:10]
        if not _DATE_RE.match(date_str):
            raise ValueError(f"Geçersiz tarih biçimi: {value!r}")
        datetime.strptime(date_str, "%Y-%m-%d")
        return date_str

    @staticmethod
    def _escape_like(text: str) -> str:
        """PostgreSQL LIKE joker karakterlerini (%, _, \\) kaçış karakteriyle etkisizleştirir."""
        return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

    @staticmethod
    def _validate_expense_id(expense_id: object) -> Optional[int]:
        """Harcama ID değerinin pozitif tam sayı olduğunu doğrular."""
        if isinstance(expense_id, bool):
            return None
        try:
            eid = int(expense_id)
            return eid if eid > 0 else None
        except (TypeError, ValueError):
            return None

    def get_expenses(
        self,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        person_name: Optional[str] = None,
        category: Optional[str] = None,
        search: Optional[str] = None,
        limit: int = 500,
        branch_id: Optional[int] = None,
    ) -> List[Dict]:
        """Belirtilen kapsama (Genel Merkez veya belirli şube) ait şirket/ortak harcamalarını getirir."""
        try:
            b_cond, b_params = self._build_branch_filter(branch_id, "ce")
            s_date = self._normalize_date(start_date, allow_none=True)
            e_date = self._normalize_date(end_date, allow_none=True)
            safe_limit = max(1, min(int(limit), 5000))

            sql = f"""
                SELECT 
                    ce.id,
                    ce.branch_id,
                    ce.expense_date,
                    ce.person_name,
                    ce.amount,
                    ce.category,
                    ce.location_destination,
                    ce.payment_method,
                    ce.document_no,
                    ce.description,
                    ce.created_by,
                    ce.created_at,
                    ce.updated_at,
                    u.full_name as created_by_name,
                    b.name as branch_name
                FROM CompanyExpenses ce
                LEFT JOIN Users u ON ce.created_by = u.id
                LEFT JOIN Branches b ON ce.branch_id = b.id
                WHERE {b_cond}
            """
            params = list(b_params)

            if s_date:
                sql += " AND ce.expense_date >= %s"
                params.append(s_date)

            if e_date:
                sql += " AND ce.expense_date <= %s"
                params.append(e_date)

            if person_name and person_name != "Tümü":
                sql += " AND LOWER(TRIM(ce.person_name)) = LOWER(TRIM(%s))"
                params.append(str(person_name).strip()[:200])

            if category and category != "Tümü":
                sql += " AND ce.category = %s"
                params.append(str(category).strip()[:100])

            if search and search.strip():
                escaped = self._escape_like(search.strip().lower()[:100])
                s_param = f"%{escaped}%"
                sql += """ AND (
                    LOWER(ce.person_name) LIKE %s ESCAPE '\\' OR 
                    LOWER(COALESCE(ce.location_destination, '')) LIKE %s ESCAPE '\\' OR 
                    LOWER(COALESCE(ce.description, '')) LIKE %s ESCAPE '\\' OR 
                    LOWER(COALESCE(ce.document_no, '')) LIKE %s ESCAPE '\\'
                )"""
                params.extend([s_param, s_param, s_param, s_param])

            sql += " ORDER BY ce.expense_date DESC, ce.id DESC LIMIT %s"
            params.append(safe_limit)

            return db.fetch_all(sql, tuple(params))
        except Exception as e:
            logger.error(f"get_expenses hatası: {e}")
            return []

    def get_expense(self, expense_id: int, branch_id: Optional[int] = _UNSET) -> Optional[Dict]:
        """Tekil harcama detayını kapsam kontrolüyle getirir."""
        try:
            eid = self._validate_expense_id(expense_id)
            if eid is None:
                return None

            sql = """
                SELECT 
                    ce.*,
                    u.full_name as created_by_name,
                    b.name as branch_name
                FROM CompanyExpenses ce
                LEFT JOIN Users u ON ce.created_by = u.id
                LEFT JOIN Branches b ON ce.branch_id = b.id
                WHERE ce.id = %s
            """
            params: List[object] = [eid]

            if branch_id is not _UNSET:
                b_cond, b_params = self._build_branch_filter(branch_id, "ce")
                sql += f" AND {b_cond}"
                params.extend(b_params)

            return db.fetch_one(sql, tuple(params))
        except Exception as e:
            logger.error(f"get_expense hatası: {e}")
            return None

    def add_expense(
        self,
        data: Dict,
        user_id: Optional[int] = None,
        branch_id: Optional[int] = _UNSET,
    ) -> Tuple[bool, str, Optional[int]]:
        """Yeni genel şirket / ortak harcaması ekler."""
        try:
            person_name = (data.get('person_name') or '').strip()
            if not person_name:
                return False, "Kime / Harcayan Kişi adı boş bırakılamaz!", None
            if len(person_name) > 200:
                return False, "Kişi / Ortak adı en fazla 200 karakter olabilir!", None

            amount = to_decimal(data.get('amount', 0))
            if amount.is_nan() or amount.is_infinite() or amount <= Decimal('0'):
                return False, "Harcama tutarı 0'dan büyük olmalıdır!", None
            if amount > _MAX_AMOUNT:
                return False, "Harcama tutarı izin verilen azami sınırı aşıyor!", None

            expense_date = self._normalize_date(data.get('expense_date'), allow_none=False)
            category = (data.get('category') or "Ortak Özel Harcama").strip()[:100]
            location = (data.get('location_destination') or '').strip()[:255] or None
            payment_method = (data.get('payment_method') or "Nakit").strip()[:50]
            doc_no = (data.get('document_no') or '').strip()[:100] or None
            description = (data.get('description') or '').strip()[:5000] or None

            raw_branch = data.get('branch_id') if branch_id is _UNSET else branch_id
            effective_branch_id = self._normalize_branch_id(raw_branch)

            if effective_branch_id is not None:
                b_row = db.fetch_one(
                    "SELECT id FROM Branches WHERE id = %s AND is_active = TRUE",
                    (effective_branch_id,)
                )
                if not b_row:
                    return False, "Geçersiz veya pasif şube seçimi!", None

            new_id = db.execute_query("""
                INSERT INTO CompanyExpenses (
                    branch_id, expense_date, person_name, amount,
                    category, location_destination, payment_method,
                    document_no, description, created_by
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id
            """, (
                effective_branch_id, expense_date, person_name, float(amount),
                category, location, payment_method,
                doc_no, description, user_id
            ))
            logger.info(
                f"💼 Şirket/Ortak Harcaması Eklendi: ID={new_id}, Şube={effective_branch_id}, "
                f"Kişi={person_name}, Tutar={amount} ₺"
            )
            return True, "Harcama kaydı başarıyla eklendi.", new_id
        except ValueError as ve:
            return False, f"Geçersiz veri: {ve}", None
        except Exception as e:
            logger.error(f"add_expense hatası: {e}")
            return False, f"Harcama eklenirken hata: {str(e)}", None

    def update_expense(
        self,
        expense_id: int,
        data: Dict,
        user_id: Optional[int] = None,
        branch_id: Optional[int] = _UNSET,
    ) -> Tuple[bool, str]:
        """Mevcut şirket / ortak harcamasını kapsam kontrolüyle günceller."""
        try:
            eid = self._validate_expense_id(expense_id)
            if eid is None:
                return False, "Geçersiz harcama kimliği!"

            existing = self.get_expense(eid, branch_id=branch_id)
            if not existing:
                return False, "Harcama kaydı bulunamadı veya bu şubeye ait değil!"

            person_name = (data.get('person_name') if 'person_name' in data else existing.get('person_name') or '').strip()
            if not person_name:
                return False, "Kişi/Ortak adı boş bırakılamaz!"
            if len(person_name) > 200:
                return False, "Kişi / Ortak adı en fazla 200 karakter olabilir!"

            amount = to_decimal(data.get('amount', existing.get('amount', 0)))
            if amount.is_nan() or amount.is_infinite() or amount <= Decimal('0'):
                return False, "Harcama tutarı 0'dan büyük olmalıdır!"
            if amount > _MAX_AMOUNT:
                return False, "Harcama tutarı izin verilen azami sınırı aşıyor!"

            raw_date = data.get('expense_date') if data.get('expense_date') else existing.get('expense_date')
            expense_date = self._normalize_date(raw_date, allow_none=False)
            category = (data.get('category') or existing.get('category') or "Ortak Özel Harcama").strip()[:100]
            location_raw = data.get('location_destination') if 'location_destination' in data else existing.get('location_destination')
            location = (location_raw or '').strip()[:255] or None
            payment_method = (data.get('payment_method') or existing.get('payment_method') or "Nakit").strip()[:50]
            doc_raw = data.get('document_no') if 'document_no' in data else existing.get('document_no')
            doc_no = (doc_raw or '').strip()[:100] or None
            desc_raw = data.get('description') if 'description' in data else existing.get('description')
            description = (desc_raw or '').strip()[:5000] or None

            # Mevcut kaydın şube sahipliği korunur; kapsam dışı şube değişimi engellenir
            target_branch_id = (
                self._normalize_branch_id(existing.get('branch_id'))
                if branch_id is _UNSET
                else self._normalize_branch_id(branch_id)
            )
            b_cond, b_params = self._build_branch_filter(target_branch_id)

            updated_rows = db.execute_query(f"""
                UPDATE CompanyExpenses 
                SET branch_id = %s,
                    expense_date = %s,
                    person_name = %s,
                    amount = %s,
                    category = %s,
                    location_destination = %s,
                    payment_method = %s,
                    document_no = %s,
                    description = %s,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = %s AND {b_cond}
            """, (
                target_branch_id, expense_date, person_name, float(amount),
                category, location, payment_method,
                doc_no, description, eid, *b_params
            ))

            if not updated_rows:
                return False, "Harcama kaydı güncellenemedi veya kapsam yetkisi yok!"

            logger.info(
                f"💼 Şirket/Ortak Harcaması Güncellendi: ID={eid}, Şube={target_branch_id}, "
                f"Kişi={person_name}, Tutar={amount} ₺"
            )
            return True, "Harcama kaydı başarıyla güncellendi."
        except ValueError as ve:
            return False, f"Geçersiz veri: {ve}"
        except Exception as e:
            logger.error(f"update_expense hatası: {e}")
            return False, f"Güncelleme hatası: {str(e)}"

    def delete_expense(
        self,
        expense_id: int,
        user_id: Optional[int] = None,
        branch_id: Optional[int] = _UNSET,
    ) -> Tuple[bool, str]:
        """Harcama kaydını kapsam kontrolüyle siler."""
        try:
            eid = self._validate_expense_id(expense_id)
            if eid is None:
                return False, "Geçersiz harcama kimliği!"

            existing = self.get_expense(eid, branch_id=branch_id)
            if not existing:
                return False, "Harcama kaydı bulunamadı veya bu şubeye ait değil!"

            p_name = existing.get('person_name', 'Kayıt')
            amount = existing.get('amount', 0)
            target_branch_id = (
                self._normalize_branch_id(existing.get('branch_id'))
                if branch_id is _UNSET
                else self._normalize_branch_id(branch_id)
            )
            b_cond, b_params = self._build_branch_filter(target_branch_id)

            deleted_rows = db.execute_query(
                f"DELETE FROM CompanyExpenses WHERE id = %s AND {b_cond}",
                (eid, *b_params)
            )
            if not deleted_rows:
                return False, "Harcama kaydı silinemedi veya kapsam yetkisi yok!"

            logger.info(
                f"🗑️ Şirket/Ortak Harcaması Silindi: ID={eid}, Şube={target_branch_id}, "
                f"Kişi={p_name}, Tutar={amount}"
            )
            return True, f"'{p_name}' adına ait {amount:,.2f} ₺ tutarındaki harcama kaydı silindi."
        except Exception as e:
            logger.error(f"delete_expense hatası: {e}")
            return False, f"Silme hatası: {str(e)}"

    def get_summary_stats(
        self,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        branch_id: Optional[int] = None,
    ) -> Dict:
        """Seçili kapsam (Genel Merkez veya belirli şube) için özet KPI ve istatistikleri hesaplar."""
        try:
            b_cond, b_params = self._build_branch_filter(branch_id)
            s_date = self._normalize_date(start_date, allow_none=True)
            e_date = self._normalize_date(end_date, allow_none=True)

            sql = f"""
                SELECT 
                    COUNT(*) as total_count,
                    COALESCE(SUM(amount), 0) as total_amount,
                    COALESCE(SUM(CASE WHEN category IN ('Ortak Özel Harcama', 'Ortak Avans / Kâr Payı Çekimi') THEN amount ELSE 0 END), 0) as partner_drawings,
                    COALESCE(SUM(CASE WHEN category NOT IN ('Ortak Özel Harcama', 'Ortak Avans / Kâr Payı Çekimi') THEN amount ELSE 0 END), 0) as company_expenses
                FROM CompanyExpenses
                WHERE {b_cond}
            """
            params = list(b_params)
            if s_date:
                sql += " AND expense_date >= %s"
                params.append(s_date)
            if e_date:
                sql += " AND expense_date <= %s"
                params.append(e_date)

            row = db.fetch_one(sql, tuple(params)) or {}

            # Bu ayki toplam (yalnızca ilgili kapsam için)
            now = datetime.now()
            first_day = date(now.year, now.month, 1).strftime('%Y-%m-%d')
            month_row = db.fetch_one(f"""
                SELECT COALESCE(SUM(amount), 0) as month_total, COUNT(*) as month_count
                FROM CompanyExpenses
                WHERE {b_cond} AND expense_date >= %s
            """, tuple(b_params + [first_day])) or {}

            return {
                'total_count': int(row.get('total_count', 0)),
                'total_amount': float(row.get('total_amount', 0.0)),
                'partner_drawings': float(row.get('partner_drawings', 0.0)),
                'company_expenses': float(row.get('company_expenses', 0.0)),
                'month_total': float(month_row.get('month_total', 0.0)),
                'month_count': int(month_row.get('month_count', 0))
            }
        except Exception as e:
            logger.error(f"get_summary_stats hatası: {e}")
            return {
                'total_count': 0,
                'total_amount': 0.0,
                'partner_drawings': 0.0,
                'company_expenses': 0.0,
                'month_total': 0.0,
                'month_count': 0
            }

    def get_distinct_persons(self, branch_id: Optional[int] = None) -> List[str]:
        """Seçili kapsamdaki kayıtlı kişi / ortak isimlerini listeler."""
        try:
            b_cond, b_params = self._build_branch_filter(branch_id)
            rows = db.fetch_all(
                f"SELECT DISTINCT person_name FROM CompanyExpenses "
                f"WHERE {b_cond} AND person_name IS NOT NULL AND TRIM(person_name) != '' "
                f"ORDER BY person_name",
                tuple(b_params)
            )
            return [r['person_name'] for r in rows]
        except Exception as e:
            logger.error(f"get_distinct_persons hatası: {e}")
            return []

    def get_persons_summary(
        self,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        search: Optional[str] = None,
        branch_id: Optional[int] = None,
    ) -> List[Dict]:
        """
        Seçili kapsamdaki kişi / ortak bazında şirketten alınan toplam tutarı özetler.
        """
        try:
            b_cond, b_params = self._build_branch_filter(branch_id, "ce")
            s_date = self._normalize_date(start_date, allow_none=True)
            e_date = self._normalize_date(end_date, allow_none=True)

            sql = f"""
                SELECT 
                    ce.person_name,
                    COUNT(*) as expense_count,
                    COALESCE(SUM(ce.amount), 0) as total_amount,
                    COALESCE(SUM(CASE WHEN ce.category IN ('Ortak Özel Harcama', 'Ortak Avans / Kâr Payı Çekimi') THEN ce.amount ELSE 0 END), 0) as personal_amount,
                    COALESCE(SUM(CASE WHEN ce.category NOT IN ('Ortak Özel Harcama', 'Ortak Avans / Kâr Payı Çekimi') THEN ce.amount ELSE 0 END), 0) as company_amount,
                    MAX(ce.expense_date) as last_expense_date,
                    MIN(ce.expense_date) as first_expense_date
                FROM CompanyExpenses ce
                WHERE {b_cond}
            """
            params = list(b_params)
            if s_date:
                sql += " AND ce.expense_date >= %s"
                params.append(s_date)
            if e_date:
                sql += " AND ce.expense_date <= %s"
                params.append(e_date)
            if search and search.strip():
                escaped = self._escape_like(search.strip().lower()[:100])
                sql += " AND LOWER(ce.person_name) LIKE %s ESCAPE '\\'"
                params.append(f"%{escaped}%")

            sql += " GROUP BY ce.person_name ORDER BY total_amount DESC, expense_count DESC"
            return db.fetch_all(sql, tuple(params))
        except Exception as e:
            logger.error(f"get_persons_summary hatası: {e}")
            return []

    def get_expenses_by_person(
        self,
        person_name: str,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        branch_id: Optional[int] = None,
    ) -> List[Dict]:
        """Belirli bir kişinin / ortağın ilgili kapsamdaki tüm harcama detaylarını getirir."""
        return self.get_expenses(
            start_date=start_date,
            end_date=end_date,
            person_name=person_name,
            limit=1000,
            branch_id=branch_id,
        )


company_expense_service = CompanyExpenseService()
