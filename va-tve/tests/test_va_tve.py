

# ---- la casilla del plugin en «Seguir viendo» --------------------------------

def test_continue_watching_default_on_and_off(monkeypatch):
    import va_tve as m
    prov = m.TveMoviesProvider()
    monkeypatch.setattr(m, "_cfg", lambda: {})
    assert prov.continue_watching is True          # defecto: sí
    monkeypatch.setattr(m, "_cfg", lambda: {"continue_watching": "off"})
    assert prov.continue_watching is False         # el dueño dice no
    monkeypatch.setattr(m, "_cfg", lambda: {"continue_watching": "on"})
    assert prov.continue_watching is True
