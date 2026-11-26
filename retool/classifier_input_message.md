<!--
Mensagem de entrada (user message) do agente classificador no Retool.

Um produto por vez (dentro de um Loop, logo depois do bloco do scraper):
  troque `scrapeProduct.data` pelo nome do seu bloco Python.

Vários produtos de uma vez: use o mesmo texto e passe a lista inteira
(`scrapeProducts.data`); o agente responde com uma lista na mesma ordem.

O mesmo texto pode ser montado no próprio Python com `classifier_message(result)`,
que também tira os campos que o classificador não usa.
-->
Classifique o produto abaixo em `category` e `sub_category`, seguindo as listas e as regras das suas instruções.

<produto>
{{ JSON.stringify(scrapeProduct.data, null, 2) }}
</produto>

Responda somente com o JSON no formato definido.
