# Histórico de mercado

Consulte GET /api/history/USDJPY_otc?period=5&limit=2000 no mesmo servidor da API. Teste também pelo Swagger em /docs. Não requer outra sessão.

- period é o período das velas em segundos. A origem precisa aceitar o período.
- ticks contém objetos {t,p} em ordem crescente. O horário Unix em segundos mantém as frações. O cache elimina repetições de horário e preço juntos.
- candles contém objetos {t,open,high,low,close} em ordem crescente. t indica a abertura. Não usamos o sexto valor como volume. As velas do servidor podem terminar antes dos ticks.
- limit seleciona os últimos itens de cada série independentemente, de 1 a 10000. before é um limite superior exclusivo em segundos para as duas séries.
- received_at indica em segundos Unix a chegada do último lote ao servidor, não a hora do último preço.
- Sem cache ou com refresh=true, a API solicita changeSymbol e espera um lote do mesmo ativo e período. Essa solicitação pode alterar o período na conexão compartilhada. Se outro ativo estiver no relay, a consulta que exige assinatura retorna 409. Falta de resposta em 10 segundos retorna 504.
- O armazenamento em memória mescla lotes de updateHistoryNewFast e updateHistoryNew, até 16 combinações de ativo e período por cliente e 10000 registros por série. Uma reinicialização apaga o cache. before não busca lotes antigos na corretora. Pode haver lacunas.
- Para acompanhar ao vivo, abra /ws/market/USDJPY_otc, guarde ticks recebidos enquanto consulta o histórico e mescle por (t,p). A rota de histórico incorpora cada tick recebido sem precisar de refresh. O WebSocket continua enviando apenas ticks ao vivo.
- Testes locais com as dependências da API e httpx instalado, na raiz do projeto

    python -m unittest discover -s tests -p test_market_history.py -v

## Tick com histórico sincronizado

GET /api/ticks/USDJPY_otc?period=5&limit=100 mantém os campos do último tick e acrescenta candles, as_of, period, history_received_at e missing_intervals. O padrão é 100 intervalos de 5 segundos, com limite de 2000 intervalos. A rota geral /api/ticks e o WebSocket continuam com seus formatos anteriores.

O horário de referência as_of é o timestamp original do último tick disponível. Ele pode estar atrasado. Cada vela usa o intervalo [t, t + period) em segundos Unix. A última vela está aberta (closed=false) e seu close coincide com price. Para intervalos encerrados, priorizamos velas nativas. Quando faltam velas, usamos os ticks observados e informamos source=ticks e tick_count. closed indica que o intervalo terminou e não garante que todos os ticks chegaram. Os intervalos sem amostras aparecem em missing_intervals. Não há interpolação.

A primeira consulta de cada ativo e período solicita o histórico quando ausente e pode levar até 10 segundos além da espera pelo tick. Para solicitar outro lote, use refresh=true. Para receber somente o tick, use include_candles=false. A coleta mantém até 10000 ticks ao vivo por ativo em memória para até 16 ativos. O histórico não substitui uma cotação ao vivo. Sem tick, a consulta retorna 404 após wait_timeout.

## Continuidade automática

As duas consultas usam os segundos originais da Pocket Option, sem ajuste de fuso. O histórico mescla a cada leitura o lote e o fluxo do ativo por (t,p), em ordem temporal. as_of indica o último tick da página. includes_live indica presença de fluxo no cache do ativo. As velas nativas encerradas mantêm o formato anterior. As reconstruídas trazem source=ticks, tick_count e closed. A vela aberta pode mudar. Com before, são exibidos apenas intervalos terminados até o corte.

tick_gaps lista pares de timestamps consecutivos separados por mais de 2 segundos na página. Isso pode ser uma pausa natural. candle_gaps lista faixas vazias [início, fim exclusivo) entre velas retornadas. Nenhum preço é inventado.

Na próxima leitura sem before de history ou ticks com velas, uma pausa maior que 2 s ou intervalo vazio entre amostras nos 600 s recentes dispara pedido de novo lote. Também ocorre após 10 s sem lote ou avanço do fluxo (stale). O relógio monotônico local mede somente a inatividade. O reparo espera até 3 s e limita as tentativas automáticas a uma por 30 s por ativo e período. Se o lote inicial já contém lacunas, aplica a mesma espera. repair_received, quando presente em history, indica se chegou um lote durante o reparo, sem garantir cobertura. Em falha mantém o cache disponível. Não troca o ativo de um stream ocupado. A recuperação depende do alcance do lote recente da corretora e do cache da sessão.
