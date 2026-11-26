"""Estado do resumo (resNFe) derivado dos eventos de ciência e intervalo mínimo entre buscas."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from api import app
from api.app import (
    definir_consultor_dist_dfe,
    definir_repositorio_recebidas,
    obter_repositorio_lotes,
)
from sefaz.controle_nsu import (
    CSTAT_DOCS_LOCALIZADOS,
    CSTAT_NENHUM_DOC,
    ErroBloqueioSEFAZ,
    EstadoCursorNSU,
    hora_local_hhmm,
    verificar_janela_consulta,
)
from sefaz.descompactador import compactar_xml_para_doc_zip_b64, processar_item_doc_zip
from sefaz.dist_dfe import ItemDocZip, RespostaDistDFe, resolver_intervalo_sefaz_minutos
from sefaz.storage import RepositorioDistDFeSQLite, sincronizar_dist_dfe

FIXTURES_DIR = Path(__file__).parent / "fixtures"
CHAVE_NFE_1001 = "35260311222333000181550010000010011100010010"
CHAVE_RESUMO_1007 = "35260311222333000181550010000010071100010073"
AGORA = datetime(2026, 3, 19, 10, 0, tzinfo=UTC)


def _item(nsu: str, schema: str, xml: bytes) -> ItemDocZip:
    return ItemDocZip(
        nsu=nsu, schema_xml=schema, conteudo_base64=compactar_xml_para_doc_zip_b64(xml)
    )


def _xml_evento(tipo: str, chave: str) -> bytes:
    base = (FIXTURES_DIR / "nfe_evento_cancelamento.xml").read_text(encoding="utf-8")
    return base.replace("110111", tipo).replace(CHAVE_NFE_1001, chave).encode("utf-8")


def _repo_com_resumo(tmp_path: Path) -> RepositorioDistDFeSQLite:
    repo = RepositorioDistDFeSQLite(tmp_path / "ciencia.db")
    xml = (FIXTURES_DIR / "nfe_resumo.xml").read_bytes()
    resumo = processar_item_doc_zip(_item("000000000000001", "resNFe_v1.01.xsd", xml))
    assert repo.salvar_documento_processado(resumo, ambiente=2) == "NOVA"
    return repo


def _salvar_evento(repo: RepositorioDistDFeSQLite, tipo: str, nsu: str) -> None:
    xml = _xml_evento(tipo, CHAVE_RESUMO_1007)
    ev = processar_item_doc_zip(_item(nsu, "procEventoNFe_v1.00.xsd", xml))
    assert repo.salvar_documento_processado(ev, ambiente=2) == "EVENTO"


class TestEstadoDoResumoPelosEventos:
    def test_resumo_sem_evento_continua_exigindo_manifestacao(self, tmp_path: Path) -> None:
        nota = _repo_com_resumo(tmp_path).obter_nota_recebida(CHAVE_RESUMO_1007)
        assert nota is not None
        assert nota.manifestacao_necessaria is True
        assert nota.ciencia_registrada is False
        assert nota.ciencia_registrada_em is None

    @pytest.mark.parametrize("tipo", ["210210", "210200"])
    def test_resumo_com_ciencia_ou_confirmacao_aguarda_xml_completo(
        self, tmp_path: Path, tipo: str
    ) -> None:
        repo = _repo_com_resumo(tmp_path)
        _salvar_evento(repo, tipo, "000000000000002")
        nota = repo.obter_nota_recebida(CHAVE_RESUMO_1007)
        assert nota is not None
        assert nota.manifestacao_necessaria is True
        assert nota.ciencia_registrada is True
        assert nota.ciencia_registrada_em is not None
        assert nota.ciencia_registrada_em.date().isoformat() == "2026-03-10"
        listada = next(n for n in repo.listar_notas_recebidas() if n.chave == CHAVE_RESUMO_1007)
        assert listada.ciencia_registrada is True

    def test_outro_evento_nao_conta_como_ciencia(self, tmp_path: Path) -> None:
        repo = _repo_com_resumo(tmp_path)
        _salvar_evento(repo, "210240", "000000000000002")
        nota = repo.obter_nota_recebida(CHAVE_RESUMO_1007)
        assert nota is not None
        assert nota.ciencia_registrada is False

    def test_alerta_unificado_muda_com_a_ciencia(self, tmp_path: Path) -> None:
        repo = _repo_com_resumo(tmp_path)
        antes = repo.obter_notas_como_resultados()[0].alertas[0]
        assert antes.codigo == "MANIFESTACAO_NECESSARIA"
        _salvar_evento(repo, "210210", "000000000000002")
        depois = repo.obter_notas_como_resultados()[0].alertas[0]
        assert depois.codigo == "AGUARDANDO_XML_COMPLETO"
        assert "Ciência registrada em 10/03/2026" in depois.mensagem
        assert "aguardando o XML completo" in depois.mensagem

    def test_xml_completo_substitui_o_resumo(self, tmp_path: Path) -> None:
        repo = _repo_com_resumo(tmp_path)
        _salvar_evento(repo, "210210", "000000000000002")
        base = (FIXTURES_DIR / "nfe_55_valida.xml").read_text(encoding="utf-8")
        xml = base.replace(CHAVE_NFE_1001, CHAVE_RESUMO_1007).encode("utf-8")
        completo = processar_item_doc_zip(_item("000000000000003", "procNFe_v4.00.xsd", xml))
        assert repo.salvar_documento_processado(completo, ambiente=2) == "ATUALIZADA"
        nota = repo.obter_nota_recebida(CHAVE_RESUMO_1007)
        assert nota is not None
        assert nota.categoria_schema == "NFE_COMPLETA"
        assert nota.manifestacao_necessaria is False
        alertas = repo.obter_notas_como_resultados()[0].alertas
        assert alertas == []


def _resposta(cstat: str = CSTAT_DOCS_LOCALIZADOS, ult: str = "000000000000001") -> RespostaDistDFe:
    return RespostaDistDFe(
        ambiente=2,
        ver_aplic="1.6.3",
        cstat=cstat,
        xmotivo="Documento(s) localizado(s)" if cstat == "138" else "Nenhum documento localizado",
        dh_resp=AGORA,
        ult_nsu=ult,
        max_nsu=ult,
        lote_doc_zip=[],
    )


class TestIntervaloMinimoEntreBuscas:
    def test_resolver_padrao_minimo_e_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("NFE_SEFAZ_INTERVALO_MINUTOS", raising=False)
        assert resolver_intervalo_sefaz_minutos() == 60
        monkeypatch.setenv("NFE_SEFAZ_INTERVALO_MINUTOS", "90")
        assert resolver_intervalo_sefaz_minutos() == 90
        for invalido in ("59", "0", "abc", "-5"):
            monkeypatch.setenv("NFE_SEFAZ_INTERVALO_MINUTOS", invalido)
            with pytest.raises(ValueError, match="60"):
                resolver_intervalo_sefaz_minutos()

    def test_apos_138_bloqueia_por_60_minutos_e_expoe_a_hora(self, tmp_path: Path) -> None:
        repo = RepositorioDistDFeSQLite(tmp_path / "intervalo.db")
        resumo = sincronizar_dist_dfe(
            lambda _nsu: _resposta(),
            repo,
            relogio_fn=lambda: AGORA,
            intervalo_minutos=60,
        )
        liberada = AGORA + timedelta(minutes=60)
        assert resumo.proxima_busca_liberada_em == liberada
        assert resumo.bloqueado_656 is False
        cursor = repo.obter_cursor(ambiente=2)
        assert cursor.bloqueado_ate == liberada
        assert cursor.ultimo_cstat == "138"

        with pytest.raises(ErroBloqueioSEFAZ) as exc:
            verificar_janela_consulta(cursor, agora=AGORA + timedelta(minutes=10))
        msg = str(exc.value)
        assert f"Próxima busca liberada às {hora_local_hhmm(liberada)}" in msg
        assert "o limite da SEFAZ vale por CNPJ" in msg
        assert "656" not in msg
        verificar_janela_consulta(cursor, agora=liberada)  # liberada no horário

    def test_paginas_da_mesma_rodada_nao_se_bloqueiam(self, tmp_path: Path) -> None:
        repo = RepositorioDistDFeSQLite(tmp_path / "paginas.db")
        primeira = _resposta(ult="000000000000001").model_copy(
            update={"max_nsu": "000000000000003"}
        )
        paginas = iter([primeira, _resposta(ult="000000000000003")])
        chamadas: list[str] = []

        def consultar(nsu: str) -> RespostaDistDFe:
            chamadas.append(nsu)
            return next(paginas)

        # Sem lote_doc_zip a paginação para na 1ª página (trava anti-loop); o essencial é que
        # o bloqueio só entre depois da rodada, nunca entre páginas.
        resumo = sincronizar_dist_dfe(
            consultar, repo, relogio_fn=lambda: AGORA, intervalo_minutos=60
        )
        assert len(chamadas) == resumo.paginas_consultadas
        assert resumo.proxima_busca_liberada_em == AGORA + timedelta(minutes=60)

    def test_sem_intervalo_nao_bloqueia(self, tmp_path: Path) -> None:
        repo = RepositorioDistDFeSQLite(tmp_path / "livre.db")
        resumo = sincronizar_dist_dfe(
            lambda _nsu: _resposta(CSTAT_NENHUM_DOC), repo, relogio_fn=lambda: AGORA
        )
        assert resumo.proxima_busca_liberada_em is None
        assert repo.obter_cursor(ambiente=2).bloqueado_ate is None

    def test_137_tambem_respeita_o_intervalo(self, tmp_path: Path) -> None:
        repo = RepositorioDistDFeSQLite(tmp_path / "vazio.db")
        resumo = sincronizar_dist_dfe(
            lambda _nsu: _resposta(CSTAT_NENHUM_DOC),
            repo,
            relogio_fn=lambda: AGORA,
            intervalo_minutos=90,
        )
        assert resumo.proxima_busca_liberada_em == AGORA + timedelta(minutes=90)

    def test_bloqueio_656_continua_com_a_mensagem_propria(self) -> None:
        cursor = EstadoCursorNSU(
            ambiente=2,
            bloqueado_ate=AGORA + timedelta(hours=1),
            ultimo_cstat="656",
            ultimo_motivo="Consumo Indevido",
        )
        with pytest.raises(ErroBloqueioSEFAZ, match="656"):
            verificar_janela_consulta(cursor, agora=AGORA)


class TestApiIntervalo:
    @pytest.fixture
    def client(self, tmp_path: Path) -> Iterator[TestClient]:
        definir_repositorio_recebidas(RepositorioDistDFeSQLite(tmp_path / "api.db"))
        obter_repositorio_lotes().limpar()
        yield TestClient(app)
        definir_consultor_dist_dfe(None)

    def test_status_e_sincronizacao_informam_o_intervalo(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("NFE_SEFAZ_INTERVALO_MINUTOS", raising=False)
        definir_consultor_dist_dfe(lambda _nsu: _resposta())
        resp = client.post("/api/recebidas/sincronizar")
        assert resp.status_code == 200
        assert resp.json()["proxima_busca_liberada_em"] is not None

        status = client.get("/api/recebidas/status").json()
        assert status["bloqueado"] is True
        assert status["tipo_bloqueio"] == "intervalo"
        assert status["intervalo_minutos"] == 60
        assert "limite da SEFAZ vale por CNPJ" in status["motivo_bloqueio"]
        assert status["proxima_busca_liberada_em"] is not None

        resp2 = client.post("/api/recebidas/sincronizar")
        assert resp2.status_code == 429
        assert "Próxima busca liberada às" in resp2.json()["detail"]

    def test_intervalo_invalido_no_env_vira_400(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("NFE_SEFAZ_INTERVALO_MINUTOS", "10")
        assert client.post("/api/recebidas/sincronizar").status_code == 400

    def test_lista_expoe_ciencia_registrada(self, client: TestClient, tmp_path: Path) -> None:
        repo = _repo_com_resumo(tmp_path)
        definir_repositorio_recebidas(repo)
        _salvar_evento(repo, "210210", "000000000000002")
        notas = client.get("/api/recebidas").json()["notas"]
        nota = next(n for n in notas if n["chave"] == CHAVE_RESUMO_1007)
        assert nota["manifestacao_necessaria"] is True
        assert nota["ciencia_registrada"] is True
        assert nota["ciencia_registrada_em"].startswith("2026-03-10")


def test_cli_imprime_proxima_busca_liberada(capsys: pytest.CaptureFixture[str]) -> None:
    from api.cli import _imprimir_resumo_sync_terminal
    from sefaz.storage import ResumoExecucaoSync

    liberada = AGORA + timedelta(minutes=60)
    resumo = ResumoExecucaoSync(
        cursor=EstadoCursorNSU(ambiente=2, ultimo_cstat="138", bloqueado_ate=liberada),
        proxima_busca_liberada_em=liberada,
    )
    _imprimir_resumo_sync_terminal(resumo)
    saida = capsys.readouterr().out
    assert f"Próxima busca liberada às       : {hora_local_hhmm(liberada)}" in saida
    assert "o limite da SEFAZ vale por CNPJ" in saida


@pytest.mark.parametrize("arquivo", ["README.md", "README.en.md"])
def test_readmes_documentam_intervalo_e_ciencia(arquivo: str) -> None:
    texto = (FIXTURES_DIR.parent.parent / arquivo).read_text(encoding="utf-8")
    for esperado in (
        "NFE_SEFAZ_INTERVALO_MINUTOS",
        "Próxima busca liberada às HH:MM",
        "210200",
        "aguardando o XML completo",
    ):
        assert esperado in texto
