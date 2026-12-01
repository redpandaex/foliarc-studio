package studio.foliarc.biz;

import static org.assertj.core.api.Assertions.assertThat;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.times;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import java.util.List;
import java.util.UUID;

import com.baomidou.mybatisplus.core.MybatisConfiguration;
import com.baomidou.mybatisplus.core.conditions.query.LambdaQueryWrapper;
import com.baomidou.mybatisplus.core.metadata.TableInfoHelper;
import org.apache.ibatis.builder.MapperBuilderAssistant;
import org.junit.jupiter.api.Test;
import org.mockito.ArgumentCaptor;
import studio.foliarc.biz.config.mybatis.PostgresUuidTypeHandler;
import studio.foliarc.biz.novel.service.BookService;
import studio.foliarc.biz.run.entity.AgentRunEntity;
import studio.foliarc.biz.run.mapper.AgentRunMapper;
import studio.foliarc.biz.run.service.AgentRunService;

class AgentRunListTests {
    @Test
    void scopesTheQueryToTheRequestedSectionOnlyWhenProvided() {
        var configuration = new MybatisConfiguration();
        configuration.getTypeHandlerRegistry().register(PostgresUuidTypeHandler.class);
        TableInfoHelper.initTableInfo(new MapperBuilderAssistant(configuration, "runs"), AgentRunEntity.class);
        var mapper = mock(AgentRunMapper.class);
        var books = mock(BookService.class);
        var service = new AgentRunService(mapper, null, books, null, null, null, null, null, null, null);
        UUID owner = UUID.randomUUID(), book = UUID.randomUUID(), chapter = UUID.randomUUID(), section = UUID.randomUUID();
        var run = new AgentRunEntity();
        run.setSectionId(section);
        when(mapper.selectList(any())).thenReturn(List.of(run));

        assertThat(service.listRuns(owner, book, chapter, section).getFirst().sectionId()).isEqualTo(section);
        service.listRuns(owner, book, chapter, null);

        ArgumentCaptor<LambdaQueryWrapper<AgentRunEntity>> queries = ArgumentCaptor.captor();
        verify(mapper, times(2)).selectList(queries.capture());
        var scoped = queries.getAllValues().getFirst();
        assertThat(scoped.getSqlSegment()).contains("section_id =");
        assertThat(scoped.getParamNameValuePairs().values()).containsExactlyInAnyOrder(owner, book, chapter, section);
        var wholeChapter = queries.getAllValues().getLast();
        assertThat(wholeChapter.getSqlSegment()).doesNotContain("section_id");
        assertThat(wholeChapter.getParamNameValuePairs().values()).containsExactlyInAnyOrder(owner, book, chapter);
        verify(books, times(2)).requireOwnedBook(owner, book);
    }
}
